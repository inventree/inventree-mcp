"""Tests for the InvenTreeMCP plugin.

These focus on the one thing the community reference MCP plugin gets wrong:
permission enforcement. Every tool proxies through the real DRF view classes
(see proxy.py), so a user without the relevant role must be rejected the same
way the normal REST API would reject them - holding a valid, authenticated
credential must not be enough on its own.
"""

from __future__ import annotations

import datetime
import importlib
import json
import sys
import unittest
from typing import Any, ClassVar
from unittest.mock import patch

import jsonschema
from asgiref.sync import sync_to_async
from build.models import Build, BuildItem
from build.serializers import BuildSerializer
from common.models import Attachment, Parameter, ParameterTemplate, ProjectCode
from common.serializers import ProjectCodeSerializer
from company.models import (
    Address,
    Company,
    Contact,
    ManufacturerPart,
    SupplierPart,
    SupplierPriceBreak,
)
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone
from InvenTree.api_version import INVENTREE_API_VERSION
from InvenTree.unit_test import InvenTreeTestCase
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult
from mcp_types.version import SUPPORTED_PROTOCOL_VERSIONS
from oauth2_provider.models import AccessToken, Application
from order.models import (
    PurchaseOrder,
    PurchaseOrderLineItem,
    ReturnOrder,
    ReturnOrderLineItem,
    SalesOrder,
    SalesOrderAllocation,
    SalesOrderLineItem,
    SalesOrderShipment,
)
from part.api import PartList
from part.models import BomItem, BomItemSubstitute, Part, PartCategory, PartTestTemplate
from part.serializers import PartBriefSerializer, PartSerializer
from plugin import registry
from report.models import LabelTemplate, ReportTemplate
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView
from stock.models import (
    StockItem,
    StockItemTestResult,
    StockLocation,
)
from users.models import ApiToken

try:
    # Removed from newer InvenTree core versions
    from stock.models import StockItemTracking
except ImportError:
    StockItemTracking = None

try:
    # Part pricing models moved to the 'pricing' app (with its own role) in
    # InvenTree 1.7.0 (core PR #13034) - see tools/pricing.py.
    from pricing.models import PartInternalPriceBreak, PartPricing, PartSellPriceBreak

    HAS_PRICING_ROLE = True
except ImportError:
    from part.models import PartInternalPriceBreak, PartPricing, PartSellPriceBreak

    HAS_PRICING_ROLE = False

try:
    # The audit app only exists from InvenTree 1.7.0 (core PR #13069)
    from audit.models import AuditLogEntry
except ImportError:
    AuditLogEntry = None

from . import PLUGIN_VERSION, context, settings, tool_visibility, view_resolution
from .filter_introspection import _default_ordering_fields
from .mcp_server import mcp
from .proxy import _origin_request_kwargs, call_view
from .schema_introspection import paginated_schema, serializer_schema
from .server_card import SERVER_CARD_SCHEMA, build_server_card
from .tools import discovery
from .tools._common import DEFAULT_LIMIT, MAX_LIMIT, build_query_params, clamp_limit
from .tools.attachments import get_attachment, list_attachments
from .tools.audit_log import get_audit_log_entry, list_audit_log
from .tools.bom import (
    get_bom_item,
    get_bom_substitute,
    list_bom_items,
    list_bom_substitutes,
)
from .tools.build_orders import (
    get_build_item,
    get_build_line,
    get_build_order,
    list_build_items,
    list_build_lines,
    list_build_orders,
)
from .tools.categories import get_category, list_categories
from .tools.companies import (
    get_address,
    get_company,
    get_contact,
    list_addresses,
    list_companies,
    list_contacts,
)
from .tools.discovery import RESOURCE_LOADERS, describe_filters, make_web_link
from .tools.locations import get_location, list_locations
from .tools.parameters import (
    get_parameter,
    get_parameter_template,
    list_parameter_templates,
    list_parameters,
)
from .tools.part_tests import get_part_test_template, list_part_test_templates
from .tools.parts import get_part, list_parts
from .tools.pricing import (
    PRICING_VIEW_MODULES,
    _part_pricing_path,
    _pricing_view,
    get_part_internal_price_break,
    get_part_pricing,
    get_part_sale_price_break,
    get_supplier_price_break,
    list_part_internal_price_breaks,
    list_part_sale_price_breaks,
    list_supplier_price_breaks,
)
from .tools.project_codes import get_project_code, list_project_codes
from .tools.purchase_orders import (
    get_purchase_order,
    get_purchase_order_line,
    list_purchase_order_lines,
    list_purchase_orders,
)
from .tools.return_orders import (
    get_return_order,
    get_return_order_line,
    list_return_order_lines,
    list_return_orders,
)
from .tools.sales_orders import (
    get_sales_order,
    get_sales_order_allocation,
    get_sales_order_line,
    list_sales_order_allocations,
    list_sales_order_lines,
    list_sales_orders,
)
from .tools.stock import get_stock_item, list_stock_items
from .tools.stock_history import (
    get_stock_test_result,
    get_stock_tracking,
    list_stock_test_results,
    list_stock_tracking,
)
from .tools.supplier_parts import (
    get_manufacturer_part,
    get_supplier_part,
    list_manufacturer_parts,
    list_supplier_parts,
)
from .tools.templates import (
    get_label_template,
    get_report_template,
    list_label_templates,
    list_report_templates,
)

# API version to gate parameter permission checks
PARAMETER_PERMISSION_FIX_MIN_API_VERSION = 541

# API version from which ApiToken switched to hmac-digest ("v2") storage
# (core PR #12850). Below this version, `ApiToken.key` holds the raw,
# usable plaintext token and `.token` returns a *masked* display string once
# saved. From this version on, `.key` is only the public identifier and the
# raw usable token is available via `.token` - but only in-memory, right
# after `.create()`/`.save()` (the raw secret itself is never persisted).
API_TOKEN_V2_MIN_API_VERSION = 547


def _raw_api_token(token: ApiToken) -> str:
    """Return the raw, usable token value right after creation.

    Compatible with both pre- and post-#12850 core (see
    API_TOKEN_V2_MIN_API_VERSION above) - the field that holds a usable
    bearer credential right after `ApiToken.objects.create(...)` differs
    between the two.
    """
    if INVENTREE_API_VERSION >= API_TOKEN_V2_MIN_API_VERSION:
        return token.token
    return token.key


@override_settings(PLUGIN_TESTING_SETUP=True)
class MCPToolPermissionTest(InvenTreeTestCase):
    """Verify MCP tools respect InvenTree's role-based permissions."""

    roles: ClassVar[list[str]] = [
        "part.view",
        "part_category.view",
        "stock.view",
        "stock_location.view",
        "purchase_order.view",
        "sales_order.view",
        "return_order.view",
        "build.view",
    ]

    @classmethod
    def setUpTestData(cls):
        """Create shared fixture data and a second, permission-less user."""
        super().setUpTestData()

        cls.category = PartCategory.objects.create(
            name="Widgets", description="Test category"
        )
        cls.part = Part.objects.create(
            name="Test Part",
            description="A part for MCP tests",
            category=cls.category,
            salable=True,
            purchaseable=True,
            testable=True,
        )
        cls.location = StockLocation.objects.create(
            name="Test Location", description="A location for MCP tests"
        )
        cls.stock_item = StockItem.objects.create(
            part=cls.part, quantity=10, location=cls.location
        )

        # --- Purchase order fixtures ---
        cls.supplier = Company.objects.create(
            name="Test Supplier", is_supplier=True, is_customer=False
        )
        cls.supplier_part = SupplierPart.objects.create(
            part=cls.part, supplier=cls.supplier, SKU="MCP-TEST-SKU"
        )
        cls.purchase_order = PurchaseOrder.objects.create(
            supplier=cls.supplier, reference="PO-MCP-0001"
        )
        cls.po_line = PurchaseOrderLineItem.objects.create(
            part=cls.supplier_part, order=cls.purchase_order, quantity=50
        )

        # --- Company/contact/address/manufacturer part fixtures ---
        cls.contact = Contact.objects.create(
            company=cls.supplier, name="Test Contact", email="contact@example.org"
        )
        cls.address = Address.objects.create(
            company=cls.supplier, title="Test Address", line1="1 Test Street"
        )
        cls.manufacturer = Company.objects.create(
            name="Test Manufacturer", is_manufacturer=True
        )
        cls.manufacturer_part = ManufacturerPart.objects.create(
            part=cls.part, manufacturer=cls.manufacturer, MPN="MCP-TEST-MPN"
        )

        # --- Sales order fixtures ---
        cls.customer = Company.objects.create(
            name="Test Customer", is_customer=True, is_supplier=False
        )
        cls.sales_order = SalesOrder.objects.create(
            customer=cls.customer, reference="SO-MCP-0001"
        )
        cls.so_line = SalesOrderLineItem.objects.create(
            order=cls.sales_order, part=cls.part, quantity=5
        )
        cls.shipment = cls.sales_order.shipments.first()
        if cls.shipment is None:
            cls.shipment = SalesOrderShipment.objects.create(
                order=cls.sales_order, reference="1"
            )
        cls.allocation_stock_item = StockItem.objects.create(
            part=cls.part, quantity=100, location=cls.location
        )
        cls.so_allocation = SalesOrderAllocation.objects.create(
            quantity=5,
            line=cls.so_line,
            item=cls.allocation_stock_item,
            shipment=cls.shipment,
        )

        # --- Build order fixtures ---
        cls.assembly_part = Part.objects.create(
            name="Test Assembly",
            description="Assembly for MCP tests",
            assembly=True,
            is_template=True,
        )
        # MPTT's tree_id assignment for new root nodes can collide across
        # separate TestCase classes in the same test run (a pre-existing
        # django-mptt/test-isolation quirk, not something this plugin
        # controls) - rebuild() forces consistent, non-colliding tree state
        # before the BOM relationship check below relies on tree_id.
        Part.objects.rebuild()
        cls.part.refresh_from_db()
        cls.assembly_part.refresh_from_db()
        cls.bom_item = BomItem.objects.create(
            part=cls.assembly_part, sub_part=cls.part, quantity=1
        )
        cls.build = Build.objects.create(
            part=cls.assembly_part, reference="BO-0001", quantity=10
        )
        # BuildLine objects are auto-created (one per BOM item) via a
        # post_save signal on Build - see Build.create_build_line_items().
        cls.build_line = cls.build.build_lines.first()
        cls.build_item = BuildItem.objects.create(
            build_line=cls.build_line, stock_item=cls.allocation_stock_item, quantity=1
        )

        # --- BOM fixtures ---
        # Mark cls.bom_item inherited so it's picked up by variant parts too
        # - this is the case list_bom_items(part=...) has to resolve
        # specially, see tools/bom.py's module docstring.
        cls.bom_item.inherited = True
        cls.bom_item.save()
        cls.assembly_variant = Part.objects.create(
            name="Test Assembly Variant",
            description="Variant of the assembly, for inherited-BOM tests",
            variant_of=cls.assembly_part,
            assembly=True,
        )
        cls.substitute_part = Part.objects.create(
            name="Test Substitute Part",
            description="A substitute component for MCP tests",
            component=True,
        )
        cls.bom_substitute = BomItemSubstitute.objects.create(
            bom_item=cls.bom_item, part=cls.substitute_part
        )

        # --- Attachment/Parameter fixtures ---
        # Both model_type fields are real ContentType FKs at the ORM level,
        # despite each serializing over the wire as a plain string in a
        # *different* format per resource - see tools/attachments.py's and
        # tools/parameters.py's module docstrings for why they're not
        # interchangeable.
        cls.attachment = Attachment.objects.create(
            model_type="part",
            model_id=cls.part.pk,
            link="https://example.org/datasheet.pdf",
            comment="Test datasheet",
        )
        cls.parameter_template = ParameterTemplate.objects.create(
            name="Resistance",
            units="ohm",
            model_type=ContentType.objects.get_for_model(Part),
        )
        cls.parameter = Parameter.objects.create(
            model_type=ContentType.objects.get_for_model(Part),
            model_id=cls.part.pk,
            template=cls.parameter_template,
            data="100",
        )

        # --- Return order fixtures ---
        cls.return_order = ReturnOrder.objects.create(
            customer=cls.customer, reference="RMA-MCP-0001"
        )
        cls.ro_line = ReturnOrderLineItem.objects.create(
            order=cls.return_order, item=cls.stock_item
        )

        # --- Stock tracking / test result fixtures ---
        if StockItemTracking is not None:
            cls.stock_tracking = StockItemTracking.objects.create(
                item=cls.stock_item, notes="Test tracking entry"
            )
        cls.test_template = PartTestTemplate.objects.create(
            part=cls.part, test_name="Continuity Test"
        )
        cls.stock_test_result = StockItemTestResult.objects.create(
            stock_item=cls.stock_item, template=cls.test_template, result=True
        )

        # --- Project code fixtures ---
        cls.project_code = ProjectCode.objects.create(
            code="MCP-PROJ", description="Test project code"
        )

        # A second user, deliberately given no roles at all.
        cls.no_access_user = get_user_model().objects.create_user(
            username="noaccess", password="password", email="noaccess@example.org"
        )

        # Real OAuth2 tokens for cls.user, at two different scopes - used to
        # prove a token can narrow access *below* what the user's role would
        # otherwise allow (see the oauth2_bridge.py tests below).
        cls.oauth2_app, _ = Application.objects.get_or_create(
            name="mcp-test-app",
            defaults={
                "client_type": "confidential",
                "authorization_grant_type": "client-credentials",
                "user": cls.user,
            },
        )
        expires = timezone.now() + datetime.timedelta(hours=1)
        # PartList requires *both* scopes together - the 'part' table is
        # associated with both the 'part' and 'build' rulesets (BOM/build
        # features touch parts too), so InvenTree's own dynamic scope
        # resolution combines them into one required set, not alternatives.
        cls.oauth2_token_with_part_scope = AccessToken.objects.create(
            user=cls.user,
            application=cls.oauth2_app,
            token="mcp-test-token-part-view",
            expires=expires,
            scope="r:view:part r:view:build",
        )
        cls.oauth2_token_without_part_scope = AccessToken.objects.create(
            user=cls.user,
            application=cls.oauth2_app,
            token="mcp-test-token-general-read",
            expires=expires,
            scope="g:read",
        )

        # PLUGIN_TESTING_SETUP (see class decorator) is what lets a
        # pip-installed, entry-point-distributed plugin like this one be
        # discovered inside a test run at all - without it the registry has
        # no record of 'inventree-mcp' and registry.get_plugin() stays None.
        # registry.get_plugin() also filters on active state by default, so
        # activate it too, or set_setting() in the tests below still gets None.
        registry.reload_plugins(full_reload=True, collect=True)
        registry.set_plugin_state("inventree-mcp", True)

    def _as(self, user):
        """Bind *user* as the acting MCP user for the duration of the current test.

        Uses a plain set() rather than context.reset_current_user(): Django's
        async test wrapper runs addCleanup callbacks outside the test
        coroutine's own contextvars.Context, and a Token can only be reset in
        the exact Context that produced it.
        """
        context.set_current_user(user)
        self.addCleanup(context.set_current_user, None)

    async def test_authorized_user_can_list_parts(self):
        self._as(self.user)
        result = await list_parts(search="Test Part")
        names = [p["name"] for p in result["results"]]
        self.assertIn("Test Part", names)

    async def test_authorized_user_can_get_part(self):
        self._as(self.user)
        result = await get_part(self.part.pk)
        self.assertEqual(result["name"], "Test Part")

    async def test_unauthorized_user_cannot_list_or_get_parts(self):
        """A user without the 'part' view role must not see part data via MCP."""
        self._as(self.no_access_user)

        with self.assertRaises(ToolError):
            await list_parts()

        with self.assertRaises(ToolError):
            await get_part(self.part.pk)

    async def test_unauthorized_user_cannot_list_categories_or_stock(self):
        self._as(self.no_access_user)

        with self.assertRaises(ToolError):
            await list_categories()

        with self.assertRaises(ToolError):
            await list_stock_items()

    async def test_authorized_user_can_get_category(self):
        self._as(self.user)
        result = await get_category(self.category.pk)
        self.assertEqual(result["name"], "Widgets")

    async def test_authorized_user_can_list_and_get_stock_items(self):
        self._as(self.user)

        listed = await list_stock_items(part=self.part.pk)
        ids = [s["pk"] for s in listed["results"]]
        self.assertIn(self.stock_item.pk, ids)

        detail = await get_stock_item(self.stock_item.pk)
        self.assertEqual(detail["part"], self.part.pk)

    async def test_optional_fields_can_be_toggled_via_filters(self):
        """`filters` doubles as the optional-field toggle described by
        describe_filters()'s `optional_fields` - regression test that the
        real API actually honors it end-to-end, on both a get_* tool (added
        specifically to carry this) and a list_* tool (which already passed
        `filters` straight through as query params).
        """
        self._as(self.user)

        # part_detail default_include=True on StockItemSerializer - present
        # unless explicitly turned off.
        default_detail = await get_stock_item(self.stock_item.pk)
        self.assertIn("part_detail", default_detail)

        without_detail = await get_stock_item(
            self.stock_item.pk, filters={"part_detail": False}
        )
        self.assertNotIn("part_detail", without_detail)

        # location_detail default_include=False - absent unless requested.
        listed_default = await list_stock_items(part=self.part.pk)
        self.assertNotIn("location_detail", listed_default["results"][0])

        listed_with_location = await list_stock_items(
            part=self.part.pk, filters={"location_detail": True}
        )
        self.assertIn("location_detail", listed_with_location["results"][0])

    async def test_ordering_argument_sorts_results(self):
        """The named `ordering` argument must actually sort the real queryset, not just be accepted.

        cls.stock_item (quantity=10) and cls.allocation_stock_item
        (quantity=100) share the same part - a real end-to-end check that
        `ordering="-quantity"`/`"quantity"` changes which one comes first,
        not just that the query param reaches the view unrejected.
        """
        self._as(self.user)

        descending = await list_stock_items(part=self.part.pk, ordering="-quantity")
        self.assertEqual(descending["results"][0]["pk"], self.allocation_stock_item.pk)

        ascending = await list_stock_items(part=self.part.pk, ordering="quantity")
        self.assertEqual(ascending["results"][0]["pk"], self.stock_item.pk)

    async def test_ordering_combined_with_limit_gives_top_n(self):
        """The documented "top N by X" pattern: ordering + limit together."""
        self._as(self.user)

        top_one = await list_stock_items(
            part=self.part.pk, ordering="-quantity", limit=1
        )
        self.assertEqual(len(top_one["results"]), 1)
        self.assertEqual(top_one["results"][0]["pk"], self.allocation_stock_item.pk)

    async def test_ordering_argument_reaches_every_list_tool(self):
        """The deep sort-order tests above only exercise list_stock_items - every other
        list tool's own `if ordering is not None: base["ordering"] = ordering` line
        still needs at least one real call with ordering set, or it's dead code as
        far as the test suite can tell. Spot-checks all 24 list tools at once.

        Uses each resource's own real ordering_fields (via describe_filters) rather
        than a hardcoded field name per tool, so this can't silently drift out of
        sync if a wrapped view's declared ordering_fields ever change.
        """
        self._as(self.user)

        list_tools_by_resource = {
            "part": list_parts,
            "category": list_categories,
            "stock": list_stock_items,
            "location": list_locations,
            "purchase_order": list_purchase_orders,
            "purchase_order_line": list_purchase_order_lines,
            "sales_order": list_sales_orders,
            "sales_order_line": list_sales_order_lines,
            "sales_order_allocation": list_sales_order_allocations,
            "build_order": list_build_orders,
            "build_line": list_build_lines,
            "build_item": list_build_items,
            "company": list_companies,
            "contact": list_contacts,
            "address": list_addresses,
            "manufacturer_part": list_manufacturer_parts,
            "supplier_part": list_supplier_parts,
            "bom_item": list_bom_items,
            "bom_substitute": list_bom_substitutes,
            "attachment": list_attachments,
            "parameter": list_parameters,
            "parameter_template": list_parameter_templates,
            "return_order": list_return_orders,
            "return_order_line": list_return_order_lines,
            "stock_test_result": list_stock_test_results,
            "project_code": list_project_codes,
        }

        if StockItemTracking is not None:
            list_tools_by_resource["stock_tracking"] = list_stock_tracking

        for resource, tool_fn in list_tools_by_resource.items():
            ordering_fields = describe_filters(resource)["ordering_fields"]
            self.assertTrue(
                ordering_fields, f"{resource} reports no ordering_fields to test with"
            )
            result = await tool_fn(ordering=ordering_fields[0], limit=1)
            self.assertIn(
                "results", result, f"{resource}'s list tool rejected `ordering`"
            )

    async def test_authorized_user_can_list_and_get_locations(self):
        self._as(self.user)

        listed = await list_locations(search="Test Location")
        names = [location["name"] for location in listed["results"]]
        self.assertIn("Test Location", names)

        detail = await get_location(self.location.pk)
        self.assertEqual(detail["name"], "Test Location")

    async def test_unauthorized_user_cannot_get_category_stock_or_location(self):
        """Denial coverage for the detail/get tools, not just the list ones above."""
        self._as(self.no_access_user)

        with self.assertRaises(ToolError):
            await get_category(self.category.pk)

        with self.assertRaises(ToolError):
            await get_stock_item(self.stock_item.pk)

        with self.assertRaises(ToolError):
            await list_locations()

        with self.assertRaises(ToolError):
            await get_location(self.location.pk)

    async def test_no_bound_user_fails_closed(self):
        """Calling a tool with no bound user (e.g. outside of a real MCP request) must fail."""
        with self.assertRaises(PermissionError):
            await list_parts()

    async def test_limit_is_clamped(self):
        """A caller-supplied limit above the cap must not be passed straight through."""
        self._as(self.user)
        result = await list_parts(limit=10_000)
        self.assertLessEqual(len(result["results"]), 100)

    async def test_filters_dict_reaches_the_real_view(self):
        """The generic `filters` argument must actually apply against the real API, not be ignored."""
        self._as(self.user)

        active = await list_parts(search="Test Part", filters={"active": True})
        self.assertIn("Test Part", [p["name"] for p in active["results"]])

        inactive_only = await list_parts(search="Test Part", filters={"active": False})
        self.assertNotIn("Test Part", [p["name"] for p in inactive_only["results"]])

    async def test_filters_dict_reaches_build_and_order_views(self):
        """Spot-check the same filters-passthrough behaviour for the new order/build tools."""
        self._as(self.user)

        outstanding = await list_purchase_orders(
            supplier=self.supplier.pk, filters={"outstanding": True}
        )
        refs = [o["reference"] for o in outstanding["results"]]
        self.assertIn("PO-MCP-0001", refs)

        not_outstanding = await list_purchase_orders(
            supplier=self.supplier.pk, filters={"outstanding": False}
        )
        self.assertNotIn(
            "PO-MCP-0001", [o["reference"] for o in not_outstanding["results"]]
        )

        allocated = await list_sales_order_lines(
            order=self.sales_order.pk, filters={"allocated": True}
        )
        self.assertIn(self.so_line.pk, [line["pk"] for line in allocated["results"]])

    async def test_filters_cannot_bypass_limit_clamp(self):
        """filters={"limit": ...} must not override clamp_limit()'s pagination cap."""
        self._as(self.user)

        result = await list_parts(filters={"limit": 10_000})
        self.assertLessEqual(len(result["results"]), 100)

    async def test_read_only_setting_blocks_writes_by_default(self):
        """Even a fully-permissioned user cannot write while MCP_READ_ONLY is on (the default)."""
        self._as(self.user)

        with self.assertRaises(ToolError) as cm:
            await call_view(PartList, "POST", "/api/part/", data={})

        self.assertIn("read-only", str(cm.exception).lower())

    async def test_read_only_setting_can_be_disabled(self):
        """Disabling MCP_READ_ONLY lets a write reach the real view (and its own validation)."""
        self._as(self.user)

        def _disable_read_only():
            plugin = registry.get_plugin("inventree-mcp")
            plugin.set_setting("MCP_READ_ONLY", False)
            return plugin

        # registry/setting lookups are sync Django ORM work - must be bridged
        # the same way proxy.call_view() bridges tool calls (see AGENTS.md).
        plugin = await sync_to_async(_disable_read_only)()
        self.addCleanup(plugin.set_setting, "MCP_READ_ONLY", True)

        with self.assertRaises(ToolError) as cm:
            await call_view(PartList, "POST", "/api/part/", data={})

        self.assertNotIn("read-only", str(cm.exception).lower())

    async def test_oauth2_token_scope_can_narrow_below_user_role(self):
        """A token missing the relevant scope is rejected even though the user's role allows it.

        self.user has the 'part.view' role (see roles above), so this would
        succeed under plain role-based access - the point is that an OAuth2
        token can restrict a user's access below their normal role, not just
        confirm it.
        """
        context.set_current_user(
            self.user, oauth2_token=self.oauth2_token_without_part_scope
        )
        self.addCleanup(context.set_current_user, None)

        with self.assertRaises(ToolError):
            await list_parts()

    async def test_oauth2_token_with_matching_scope_succeeds(self):
        """A token that does carry the relevant scope is allowed, same as plain role access."""
        context.set_current_user(
            self.user, oauth2_token=self.oauth2_token_with_part_scope
        )
        self.addCleanup(context.set_current_user, None)

        result = await list_parts(search="Test Part")
        names = [p["name"] for p in result["results"]]
        self.assertIn("Test Part", names)

    async def test_authorized_user_can_list_and_get_purchase_orders(self):
        self._as(self.user)

        listed = await list_purchase_orders(supplier=self.supplier.pk)
        refs = [o["reference"] for o in listed["results"]]
        self.assertIn("PO-MCP-0001", refs)

        detail = await get_purchase_order(self.purchase_order.pk)
        self.assertEqual(detail["reference"], "PO-MCP-0001")

    async def test_authorized_user_can_list_and_get_purchase_order_lines(self):
        self._as(self.user)

        listed = await list_purchase_order_lines(order=self.purchase_order.pk)
        ids = [line["pk"] for line in listed["results"]]
        self.assertIn(self.po_line.pk, ids)

        detail = await get_purchase_order_line(self.po_line.pk)
        self.assertEqual(detail["order"], self.purchase_order.pk)

    async def test_authorized_user_can_list_and_get_sales_orders(self):
        self._as(self.user)

        listed = await list_sales_orders(customer=self.customer.pk)
        refs = [o["reference"] for o in listed["results"]]
        self.assertIn("SO-MCP-0001", refs)

        detail = await get_sales_order(self.sales_order.pk)
        self.assertEqual(detail["reference"], "SO-MCP-0001")

    async def test_authorized_user_can_list_and_get_sales_order_lines(self):
        self._as(self.user)

        listed = await list_sales_order_lines(order=self.sales_order.pk)
        ids = [line["pk"] for line in listed["results"]]
        self.assertIn(self.so_line.pk, ids)

        detail = await get_sales_order_line(self.so_line.pk)
        self.assertEqual(detail["order"], self.sales_order.pk)

    async def test_authorized_user_can_list_and_get_sales_order_allocations(self):
        self._as(self.user)

        listed = await list_sales_order_allocations(order=self.sales_order.pk)
        ids = [alloc["pk"] for alloc in listed["results"]]
        self.assertIn(self.so_allocation.pk, ids)

        detail = await get_sales_order_allocation(self.so_allocation.pk)
        self.assertEqual(detail["line"], self.so_line.pk)

    async def test_authorized_user_can_list_and_get_build_orders(self):
        self._as(self.user)

        listed = await list_build_orders(part=self.assembly_part.pk)
        refs = [b["reference"] for b in listed["results"]]
        self.assertIn("BO-0001", refs)

        detail = await get_build_order(self.build.pk)
        self.assertEqual(detail["reference"], "BO-0001")

    async def test_authorized_user_can_list_and_get_build_lines(self):
        self._as(self.user)

        listed = await list_build_lines(build=self.build.pk)
        ids = [line["pk"] for line in listed["results"]]
        self.assertIn(self.build_line.pk, ids)

        detail = await get_build_line(self.build_line.pk)
        self.assertEqual(detail["build"], self.build.pk)

    async def test_authorized_user_can_list_and_get_build_items(self):
        self._as(self.user)

        listed = await list_build_items(build=self.build.pk)
        ids = [item["pk"] for item in listed["results"]]
        self.assertIn(self.build_item.pk, ids)

        detail = await get_build_item(self.build_item.pk)
        self.assertEqual(detail["stock_item"], self.allocation_stock_item.pk)

    async def test_unauthorized_user_cannot_access_purchase_sales_or_build_data(self):
        """Denial coverage for all three new order/build domains at once."""
        self._as(self.no_access_user)

        with self.assertRaises(ToolError):
            await list_purchase_orders()
        with self.assertRaises(ToolError):
            await get_purchase_order(self.purchase_order.pk)
        with self.assertRaises(ToolError):
            await list_purchase_order_lines()
        with self.assertRaises(ToolError):
            await get_purchase_order_line(self.po_line.pk)

        with self.assertRaises(ToolError):
            await list_sales_orders()
        with self.assertRaises(ToolError):
            await get_sales_order(self.sales_order.pk)
        with self.assertRaises(ToolError):
            await list_sales_order_lines()
        with self.assertRaises(ToolError):
            await get_sales_order_line(self.so_line.pk)
        with self.assertRaises(ToolError):
            await list_sales_order_allocations()
        with self.assertRaises(ToolError):
            await get_sales_order_allocation(self.so_allocation.pk)

        with self.assertRaises(ToolError):
            await list_build_orders()
        with self.assertRaises(ToolError):
            await get_build_order(self.build.pk)
        with self.assertRaises(ToolError):
            await list_build_lines()
        with self.assertRaises(ToolError):
            await get_build_line(self.build_line.pk)
        with self.assertRaises(ToolError):
            await list_build_items()
        with self.assertRaises(ToolError):
            await get_build_item(self.build_item.pk)

    async def test_authorized_user_can_list_and_get_bom_items(self):
        self._as(self.user)

        listed = await list_bom_items(part=self.assembly_part.pk)
        ids = [item["pk"] for item in listed["results"]]
        self.assertIn(self.bom_item.pk, ids)

        detail = await get_bom_item(self.bom_item.pk)
        self.assertEqual(detail["sub_part"], self.part.pk)

    async def test_list_bom_items_resolves_inherited_rows_for_variants(self):
        """A BomItem marked inherited=True must show up when querying a *variant*
        of the part it's defined on, not just that part itself - and the
        returned row's own `part` field stays the template's ID, not the
        variant's (see tools/bom.py's module docstring).
        """
        self._as(self.user)

        listed = await list_bom_items(part=self.assembly_variant.pk)
        rows = {item["pk"]: item for item in listed["results"]}

        self.assertIn(self.bom_item.pk, rows)
        inherited_row = rows[self.bom_item.pk]
        self.assertTrue(inherited_row["inherited"])
        self.assertEqual(inherited_row["part"], self.assembly_part.pk)
        self.assertNotEqual(inherited_row["part"], self.assembly_variant.pk)

    async def test_list_bom_items_uses_filter_finds_consuming_assemblies(self):
        self._as(self.user)

        listed = await list_bom_items(uses=self.part.pk)
        ids = [item["pk"] for item in listed["results"]]
        self.assertIn(self.bom_item.pk, ids)

    async def test_authorized_user_can_list_and_get_bom_substitutes(self):
        self._as(self.user)

        listed = await list_bom_substitutes(bom_item=self.bom_item.pk)
        ids = [sub["pk"] for sub in listed["results"]]
        self.assertIn(self.bom_substitute.pk, ids)

        detail = await get_bom_substitute(self.bom_substitute.pk)
        self.assertEqual(detail["part"], self.substitute_part.pk)

    async def test_unauthorized_user_cannot_access_bom_data(self):
        self._as(self.no_access_user)

        with self.assertRaises(ToolError):
            await list_bom_items()
        with self.assertRaises(ToolError):
            await get_bom_item(self.bom_item.pk)
        with self.assertRaises(ToolError):
            await list_bom_substitutes()
        with self.assertRaises(ToolError):
            await get_bom_substitute(self.bom_substitute.pk)

    async def test_authorized_user_can_list_and_get_attachments(self):
        self._as(self.user)

        listed = await list_attachments(model_type="part", model_id=self.part.pk)
        ids = [a["pk"] for a in listed["results"]]
        self.assertIn(self.attachment.pk, ids)

        detail = await get_attachment(self.attachment.pk)
        self.assertEqual(detail["comment"], "Test datasheet")

        # cls.attachment is a link, not an uploaded file, so is_image=False
        # must include it and is_image=True must exclude it.
        not_images = await list_attachments(is_image=False)
        self.assertIn(self.attachment.pk, [a["pk"] for a in not_images["results"]])
        images_only = await list_attachments(is_image=True)
        self.assertNotIn(self.attachment.pk, [a["pk"] for a in images_only["results"]])

    async def test_unauthorized_user_cannot_read_attachments(self):
        """Attachment reads are gated by the *linked* model's own view permission.

        InvenTree core commit 528bb085d7 ("User permissions check for
        Attachment API (#12689)") closed a prior gap where Attachment reads
        had no RuleSet check at all - AttachmentList.get_queryset() now
        filters to model_types the user can view (get_viewable_attachment_
        model_types() in common/api.py), and AttachmentDetail.retrieve()
        checks the specific object's permission directly. The Attachment
        *view* itself still only requires IsAuthenticatedOrReadScope (any
        authenticated user), so unlike every other gated resource's list
        tool, list_attachments doesn't raise ToolError for a zero-role user
        - it succeeds (200) with the inaccessible attachment filtered out of
        the results instead. Only get_attachment raises, since that's where
        the per-object permission check lives.
        """
        self._as(self.no_access_user)

        listed = await list_attachments(model_type="part", model_id=self.part.pk)
        ids = [a["pk"] for a in listed["results"]]
        self.assertNotIn(self.attachment.pk, ids)

        with self.assertRaises(ToolError):
            await get_attachment(self.attachment.pk)

    async def test_authorized_user_can_list_and_get_parameters(self):
        self._as(self.user)

        listed = await list_parameters(model_type="part.part", model_id=self.part.pk)
        ids = [p["pk"] for p in listed["results"]]
        self.assertIn(self.parameter.pk, ids)

        detail = await get_parameter(self.parameter.pk)
        self.assertEqual(detail["data"], "100")

        by_template = await list_parameters(template=self.parameter_template.pk)
        self.assertIn(self.parameter.pk, [p["pk"] for p in by_template["results"]])

    async def test_authorized_user_can_list_and_get_parameter_templates(self):
        self._as(self.user)

        listed = await list_parameter_templates(search="Resistance")
        names = [t["name"] for t in listed["results"]]
        self.assertIn("Resistance", names)

        detail = await get_parameter_template(self.parameter_template.pk)
        self.assertEqual(detail["units"], "ohm")

    async def test_unauthorized_user_parameter_read_access(self):
        """Parameter reads are gated by the *linked* model's own view permission -
        but only on core versions carrying the fix (see
        PARAMETER_PERMISSION_FIX_MIN_API_VERSION above).

        On a fixed core, `ParameterMixin.get_queryset()` (common/api.py) now
        scopes Parameter reads to the model types the requesting user can
        view - closing the same "no RuleSet check at all" gap that commit
        528bb085d7 closed for Attachment, above. ParameterList/Detail still
        only require IsAuthenticatedOrReadScope, so list_parameters doesn't
        raise ToolError for a zero-role user - it succeeds (200) with the
        inaccessible parameter filtered out of the results, same as
        list_attachments. get_parameter does raise, since the filtered-out
        object 404s on retrieve.

        On a pre-fix core (e.g. the CI matrix's 'stable' leg), neither
        ParameterList/Detail has any role check at all, so both calls
        succeed and return the parameter regardless of role - the opposite
        assertion from every other gated resource's denial test.

        ParameterTemplate is unaffected either way - ParameterTemplateMixin
        uses IsStaffOrReadOnlyScope, which allows read for any authenticated
        user regardless of role, so list_parameter_templates always
        succeeds for a zero-role user.
        """
        self._as(self.no_access_user)

        listed = await list_parameters(model_type="part.part", model_id=self.part.pk)
        ids = [p["pk"] for p in listed["results"]]

        if INVENTREE_API_VERSION >= PARAMETER_PERMISSION_FIX_MIN_API_VERSION:
            self.assertNotIn(self.parameter.pk, ids)
            with self.assertRaises(ToolError):
                await get_parameter(self.parameter.pk)
        else:
            self.assertIn(self.parameter.pk, ids)
            detail = await get_parameter(self.parameter.pk)
            self.assertEqual(detail["pk"], self.parameter.pk)

        templates = await list_parameter_templates()
        self.assertTrue(templates["results"])

    async def test_authorized_user_can_list_and_get_companies(self):
        self._as(self.user)

        listed = await list_companies(is_supplier=True)
        names = [c["name"] for c in listed["results"]]
        self.assertIn("Test Supplier", names)

        detail = await get_company(self.supplier.pk)
        self.assertEqual(detail["name"], "Test Supplier")

    async def test_authorized_user_can_list_and_get_contacts(self):
        self._as(self.user)

        listed = await list_contacts(company=self.supplier.pk)
        ids = [c["pk"] for c in listed["results"]]
        self.assertIn(self.contact.pk, ids)

        detail = await get_contact(self.contact.pk)
        self.assertEqual(detail["name"], "Test Contact")

    async def test_authorized_user_can_list_and_get_addresses(self):
        self._as(self.user)

        listed = await list_addresses(company=self.supplier.pk)
        ids = [a["pk"] for a in listed["results"]]
        self.assertIn(self.address.pk, ids)

        detail = await get_address(self.address.pk)
        self.assertEqual(detail["title"], "Test Address")

    async def test_authorized_user_can_list_and_get_manufacturer_parts(self):
        self._as(self.user)

        listed = await list_manufacturer_parts(part=self.part.pk)
        ids = [mp["pk"] for mp in listed["results"]]
        self.assertIn(self.manufacturer_part.pk, ids)

        detail = await get_manufacturer_part(self.manufacturer_part.pk)
        self.assertEqual(detail["MPN"], "MCP-TEST-MPN")

    async def test_authorized_user_can_list_and_get_supplier_parts(self):
        self._as(self.user)

        listed = await list_supplier_parts(supplier=self.supplier.pk)
        ids = [sp["pk"] for sp in listed["results"]]
        self.assertIn(self.supplier_part.pk, ids)

        detail = await get_supplier_part(self.supplier_part.pk)
        self.assertEqual(detail["SKU"], "MCP-TEST-SKU")

    async def test_unauthorized_user_cannot_access_company_catalog_data(self):
        self._as(self.no_access_user)

        with self.assertRaises(ToolError):
            await list_companies()
        with self.assertRaises(ToolError):
            await get_company(self.supplier.pk)
        with self.assertRaises(ToolError):
            await list_contacts()
        with self.assertRaises(ToolError):
            await get_contact(self.contact.pk)
        with self.assertRaises(ToolError):
            await list_addresses()
        with self.assertRaises(ToolError):
            await get_address(self.address.pk)
        with self.assertRaises(ToolError):
            await list_manufacturer_parts()
        with self.assertRaises(ToolError):
            await get_manufacturer_part(self.manufacturer_part.pk)
        with self.assertRaises(ToolError):
            await list_supplier_parts()
        with self.assertRaises(ToolError):
            await get_supplier_part(self.supplier_part.pk)

    async def test_authorized_user_can_list_and_get_return_orders(self):
        self._as(self.user)

        listed = await list_return_orders(customer=self.customer.pk)
        refs = [o["reference"] for o in listed["results"]]
        self.assertIn("RMA-MCP-0001", refs)

        detail = await get_return_order(self.return_order.pk)
        self.assertEqual(detail["reference"], "RMA-MCP-0001")

    async def test_authorized_user_can_list_and_get_return_order_lines(self):
        self._as(self.user)

        listed = await list_return_order_lines(order=self.return_order.pk)
        ids = [line["pk"] for line in listed["results"]]
        self.assertIn(self.ro_line.pk, ids)

        detail = await get_return_order_line(self.ro_line.pk)
        self.assertEqual(detail["order"], self.return_order.pk)

    async def test_unauthorized_user_cannot_access_return_order_data(self):
        self._as(self.no_access_user)

        with self.assertRaises(ToolError):
            await list_return_orders()
        with self.assertRaises(ToolError):
            await get_return_order(self.return_order.pk)
        with self.assertRaises(ToolError):
            await list_return_order_lines()
        with self.assertRaises(ToolError):
            await get_return_order_line(self.ro_line.pk)

    @unittest.skipIf(StockItemTracking is None, "StockItemTracking removed from core")
    async def test_authorized_user_can_list_and_get_stock_tracking(self):
        self._as(self.user)

        listed = await list_stock_tracking(item=self.stock_item.pk)
        ids = [entry["pk"] for entry in listed["results"]]
        self.assertIn(self.stock_tracking.pk, ids)

        detail = await get_stock_tracking(self.stock_tracking.pk)
        self.assertEqual(detail["item"], self.stock_item.pk)

    async def test_authorized_user_can_list_and_get_stock_test_results(self):
        self._as(self.user)

        listed = await list_stock_test_results(stock_item=self.stock_item.pk)
        ids = [r["pk"] for r in listed["results"]]
        self.assertIn(self.stock_test_result.pk, ids)

        detail = await get_stock_test_result(self.stock_test_result.pk)
        self.assertEqual(detail["template"], self.test_template.pk)

    async def test_authorized_user_can_list_and_get_part_test_templates(self):
        self._as(self.user)

        listed = await list_part_test_templates(part=self.part.pk)
        ids = [t["pk"] for t in listed["results"]]
        self.assertIn(self.test_template.pk, ids)

        detail = await get_part_test_template(self.test_template.pk)
        self.assertEqual(detail["test_name"], "Continuity Test")
        self.assertEqual(detail["part"], self.part.pk)
        # Annotated by the view - one result is recorded in setUpTestData.
        self.assertEqual(detail["results"], 1)

    async def test_stock_test_result_template_resolves_via_get_part_test_template(
        self,
    ):
        """The `template` on a stock test result is exactly the ID
        get_part_test_template takes - the lookup list_stock_test_results'
        docstring tells clients to make.
        """
        self._as(self.user)

        result = await get_stock_test_result(self.stock_test_result.pk)
        template = await get_part_test_template(result["template"])

        self.assertEqual(template["test_name"], "Continuity Test")

    async def test_part_test_templates_include_inherited_by_default(self):
        """A test defined on a template part applies to its variants too.
        Filtering by the variant includes it unless include_inherited=False
        - a plain query parameter the view reads, not a filterset field, so
        the tool has to pass it through itself.
        """

        def make_variant_with_inherited_test():
            parent = Part.objects.create(
                name="Testable Template", is_template=True, testable=True
            )
            variant = Part.objects.create(
                name="Testable Variant", variant_of=parent, testable=True
            )
            # Same MPTT tree_id collision guard as setUpTestData above -
            # inheritance is resolved via get_ancestors().
            Part.objects.rebuild()
            inherited = PartTestTemplate.objects.create(
                part=parent, test_name="Inherited Test"
            )
            own = PartTestTemplate.objects.create(part=variant, test_name="Own Test")
            return variant.pk, inherited.pk, own.pk

        variant_pk, inherited_pk, own_pk = await sync_to_async(
            make_variant_with_inherited_test
        )()
        self._as(self.user)

        default = await list_part_test_templates(part=variant_pk)
        self.assertEqual({t["pk"] for t in default["results"]}, {inherited_pk, own_pk})

        direct = await list_part_test_templates(
            part=variant_pk, include_inherited=False
        )
        self.assertEqual({t["pk"] for t in direct["results"]}, {own_pk})

    async def test_part_test_templates_for_non_testable_part_raise(self):
        """Core only accepts testable parts for the `part` filter - that must
        surface as a clean ToolError, not an empty list that reads as "this
        part has no tests".
        """
        non_testable = await sync_to_async(Part.objects.create)(
            name="Not Testable", testable=False
        )
        self._as(self.user)

        with self.assertRaises(ToolError):
            await list_part_test_templates(part=non_testable.pk)

    async def test_unauthorized_user_cannot_access_part_test_templates(self):
        """PartTestTemplate is in the 'part' ruleset (users/ruleset.py)."""
        self._as(self.no_access_user)

        with self.assertRaises(ToolError):
            await list_part_test_templates()
        with self.assertRaises(ToolError):
            await get_part_test_template(self.test_template.pk)

    async def test_unauthorized_user_cannot_access_stock_history_data(self):
        """StockItemTracking/StockItemTestResult are both mapped to the 'stock'
        ruleset (users/ruleset.py) - a zero-role user must be denied here the
        same as list_stock_items.
        """
        self._as(self.no_access_user)

        if StockItemTracking is not None:
            with self.assertRaises(ToolError):
                await list_stock_tracking()
            with self.assertRaises(ToolError):
                await get_stock_tracking(self.stock_tracking.pk)
        with self.assertRaises(ToolError):
            await list_stock_test_results()
        with self.assertRaises(ToolError):
            await get_stock_test_result(self.stock_test_result.pk)

    async def test_authorized_user_can_list_and_get_project_codes(self):
        self._as(self.user)

        listed = await list_project_codes(search="MCP-PROJ")
        codes = [c["code"] for c in listed["results"]]
        self.assertIn("MCP-PROJ", codes)

        detail = await get_project_code(self.project_code.pk)
        self.assertEqual(detail["code"], "MCP-PROJ")

    async def test_unauthorized_user_can_still_read_project_codes(self):
        """Deliberately the opposite assertion from most other resources' denial tests.

        ProjectCodeList/Detail use IsStaffOrReadOnlyScope (see
        tools/project_codes.py's module docstring) - any authenticated user
        can read, not just staff or a specific-role holder. Asserting
        ToolError here (the pattern used everywhere else) would mask a real
        regression if this view's permissions ever tightened.
        """
        self._as(self.no_access_user)

        listed = await list_project_codes(search="MCP-PROJ")
        self.assertIn("MCP-PROJ", [c["code"] for c in listed["results"]])

        detail = await get_project_code(self.project_code.pk)
        self.assertEqual(detail["pk"], self.project_code.pk)

    async def test_make_web_link_builds_a_real_url_end_to_end(self):
        """Exercise the actual registered async tool (not just the sync helper
        MakeWebLinkTest covers) - confirms the sync_to_async wrapping in
        discovery.make_web_link() doesn't swallow or mis-route either the
        return value or a raised ToolError.
        """
        result = await make_web_link("purchase_order", self.purchase_order.pk)
        self.assertTrue(
            result["web_url"].endswith(
                f"/web/purchasing/purchase-order/{self.purchase_order.pk}"
            )
        )

        with self.assertRaises(ToolError):
            await make_web_link("purchase_order_line", self.po_line.pk)

    async def test_tools_list_reflects_oauth2_scope_narrowing(self):
        """Regression test for a real design bug caught during development, not a
        hypothetical: a literal HTTP OPTIONS-based capability check (the obvious
        first idea for this feature) would have shown list_parts as available to
        *any* OAuth2 token, because InvenTree's map_scope()
        (InvenTree/permissions.py) hardcodes OPTIONS to a generic "g:read" scope
        for every resource, while the real GET call requires the resource-specific
        scope - here, "r:view:part" (and, per a pre-existing scope-combination
        quirk, "r:view:build" too - see cls.oauth2_token_with_part_scope's own
        comment). tool_visibility.py checks "GET" instead specifically to avoid
        this - see proxy.user_has_access()'s docstring for the full comparison.
        """
        context.set_current_user(
            self.user, oauth2_token=self.oauth2_token_without_part_scope
        )
        self.addCleanup(context.set_current_user, None)

        names = await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )
        self.assertNotIn("list_parts", names)

    async def test_tools_list_shows_tool_when_oauth2_scope_matches(self):
        """Positive counterpart to the test above - a token that *does* carry
        the required scope must still see the tool, not just fail closed.
        """
        context.set_current_user(
            self.user, oauth2_token=self.oauth2_token_with_part_scope
        )
        self.addCleanup(context.set_current_user, None)

        names = await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )
        self.assertIn("list_parts", names)


class ToolVisibilityTest(InvenTreeTestCase):
    """Verify tools/list only advertises tools the current caller can actually use.

    This is discovery-time filtering, not a new permission boundary -
    proxy.call_view() remains the one real enforcement point (see
    tool_visibility.py's module docstring), and MCPToolPermissionTest above
    already covers that a tool hidden here still cleanly rejects a direct
    call by name.
    """

    roles: ClassVar[list[str]] = ["part.view"]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.no_access_user = get_user_model().objects.create_user(
            username="tool_visibility_no_access",
            password="password",
            email="tool-visibility-no-access@example.org",
        )

    def _as(self, user):
        context.set_current_user(user)
        self.addCleanup(context.set_current_user, None)

    async def test_ungated_tools_are_always_visible_to_a_zero_role_user(self):
        """Exact-set assertion (not just "contains") - these are specifically the
        tools whose underlying views have no RolePermission/RuleSet gate at all
        (attachments, parameters, parameter templates, project codes - see each
        tool module's own docstring) plus describe_filters, which has no
        underlying view. Anything else appearing here would be a real
        over-exposure bug.
        """
        self._as(self.no_access_user)

        names = await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )

        self.assertEqual(
            names,
            {
                "describe_filters",
                "make_web_link",
                "list_attachments",
                "get_attachment",
                "list_parameters",
                "get_parameter",
                "list_parameter_templates",
                "get_parameter_template",
                "list_project_codes",
                "get_project_code",
                "list_report_templates",
                "get_report_template",
                "list_label_templates",
                "get_label_template",
            },
        )

    async def test_role_holder_sees_the_matching_gated_tools(self):
        self._as(self.user)

        names = await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )

        self.assertIn("list_parts", names)
        self.assertIn("get_part", names)
        # A role this user does NOT hold must stay hidden.
        self.assertNotIn("list_purchase_orders", names)
        self.assertNotIn("list_stock_items", names)

    def _enable_user_throttle(self, rate: str) -> None:
        """Turn on a per-user rate throttle for every DRF view, as a production
        (DEBUG off) InvenTree does with UserRateThrottle - tests run with
        DEBUG on, which installs no throttle classes at all.

        Patched on APIView.throttle_classes because DRF copies
        DEFAULT_THROTTLE_CLASSES onto that class attribute at import time,
        so override_settings(REST_FRAMEWORK=...) alone wouldn't reach it.
        """

        class _TestUserRateThrottle(UserRateThrottle):
            THROTTLE_RATES: ClassVar[dict[str, str]] = {"user": rate}

        patcher = patch.object(APIView, "throttle_classes", [_TestUserRateThrottle])
        patcher.start()
        self.addCleanup(patcher.stop)

        # Throttle history lives in the cache, keyed by user pk.
        cache.clear()
        self.addCleanup(cache.clear)

    async def _visible_names(self) -> set[str]:
        return await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )

    async def test_throttling_does_not_hide_tools(self):
        """Regression test for inventree-mcp#61.

        Each visibility check ran DRF's check_throttles(), and Throttled was
        caught as "no access" - so once a user's rate budget ran out
        (InvenTree's default is 60/second, ~26 checks per tools/list),
        tools/list silently dropped get/list tool pairs. The same user must
        get the same tools every time, however fast they list.
        """
        self._as(self.user)
        expected = await self._visible_names()
        self.assertIn("list_parts", expected)

        # Far below the number of checks one tools/list makes.
        self._enable_user_throttle("3/minute")

        for attempt in range(3):
            with self.subTest(attempt=attempt):
                self.assertEqual(await self._visible_names(), expected)

    async def test_visibility_checks_do_not_use_throttle_budget(self):
        """Listing tools must not eat into the user's real API rate budget -
        otherwise a few tools/list calls could get the same user's actual
        tool calls (or UI/API requests) throttled.

        Also proves the throttle is genuinely active here: real calls through
        call_view() are still throttled once their own budget is used up.
        """
        self._as(self.user)
        self._enable_user_throttle("2/minute")

        for _ in range(3):
            await self._visible_names()

        # Both of the budget's two requests are still available...
        await list_parts()
        await list_parts()

        # ...and the third real call is throttled as normal.
        with self.assertRaises(ToolError):
            await list_parts()

    async def test_purchase_order_role_holder_sees_purchase_order_tools(self):
        """Spot-check a different role than the class-level part.view - filtering
        must reflect exactly which roles a user holds, not just "has some role".
        Grants the role directly onto cls.user's existing group rather than via
        a second user/group, since RuleSet permission checks are re-evaluated
        fresh on every visible_tool_names() call (no stale-cache risk - see
        InvenTree.cache.get_session_cache()'s per-request-thread scoping, not
        persistent across calls).
        """
        await sync_to_async(self.assignRole)(
            role="purchase_order.view", group=self.group
        )
        self._as(self.user)

        names = await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )

        self.assertIn("list_purchase_orders", names)
        self.assertIn("get_purchase_order", names)
        self.assertIn("list_purchase_order_lines", names)
        self.assertIn("get_purchase_order_line", names)
        # Still no access to a role this user was never granted.
        self.assertNotIn("list_stock_items", names)

    async def test_no_bound_user_returns_every_tool_unfiltered(self):
        """Static introspection outside a real MCP request (e.g. every other test
        in this file that calls mcp.list_tools() directly without binding a
        user) must not be treated as "zero access" - there's no caller to filter
        *by*, so nothing is filtered.
        """
        all_names = {tool.name for tool in await mcp.list_tools()}

        names = await tool_visibility.visible_tool_names(all_names)

        self.assertEqual(names, all_names)

    async def test_unauthenticated_bound_identity_sees_only_tools_needing_no_auth(self):
        """A real request that resolved to an unauthenticated identity (e.g.
        REQUIRE_AUTH disabled and no credentials sent) is a real caller, not
        "no request" - unlike the unfiltered case above, it must be filtered
        down to only the tools with no underlying view at all
        (describe_filters). Even the tools that need no specific *role*
        (list_attachments, list_parameters, list_project_codes, ...) still
        require *some* authenticated user via call_view(), so an
        unauthenticated identity must not see them either - regression test
        for context.has_bound_identity() vs has_current_user().
        """
        context.set_current_user(AnonymousUser())
        self.addCleanup(context.set_current_user, None)

        names = await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )

        self.assertEqual(names, {"describe_filters", "make_web_link"})

    async def test_unavailable_resource_hides_its_tools_without_crashing(self):
        """A resource whose loader can't resolve its view class (e.g. a
        version mismatch between this plugin and the running InvenTree core
        - see view_resolution.resolve_view()) must be treated as "not
        visible", not raise and take down the whole tools/list response for
        every tool, gated or not.
        """
        self._as(self.user)

        with patch.dict(RESOURCE_LOADERS, {"part": lambda: None}):
            names = await tool_visibility.visible_tool_names(
                tool.name for tool in await mcp.list_tools()
            )

        self.assertNotIn("list_parts", names)
        self.assertNotIn("get_part", names)
        # An ungated tool (no underlying view to fail) must be unaffected.
        self.assertIn("describe_filters", names)

    async def test_every_gated_tool_has_a_visibility_entry(self):
        """Guard against a future tool shipping without a _TOOL_RESOURCES entry.

        An omission wouldn't break anything today - visible_tool_names()
        treats an unmapped name as always-visible (see its docstring for why
        that's the safe default, not fail-closed) - but it would silently
        defeat filtering for that one tool, and only a targeted check like
        this one would catch it before a user did.
        """
        all_names = {tool.name for tool in await mcp.list_tools()}
        unmapped = (
            all_names
            - set(tool_visibility._TOOL_RESOURCES)
            # Both pure metadata/utility tools with no underlying gated view:
            # describe_filters only reads static filterset/serializer
            # definitions, make_web_link only builds a URL string - neither
            # touches the database in a way any RolePermission/RuleSet check
            # applies to.
            - {"describe_filters", "make_web_link"}
        )

        self.assertEqual(unmapped, set())


class PricingToolTest(InvenTreeTestCase):
    """Pricing tools (tools/pricing.py): the part pricing summary, sale and
    internal price breaks (the 'pricing' role, from InvenTree 1.7.0 - the
    'part' role before), and supplier price breaks ('purchase_order' role).
    """

    roles: ClassVar[list[str]] = [
        "part.view",
        "purchase_order.view",
        *(["pricing.view"] if HAS_PRICING_ROLE else []),
    ]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.part = Part.objects.create(
            name="Priced Part", description="x", purchaseable=True, salable=True
        )
        cls.unpriced_part = Part.objects.create(name="Unpriced Part", description="x")

        cls.supplier_a = Company.objects.create(name="Supplier A", is_supplier=True)
        cls.supplier_b = Company.objects.create(name="Supplier B", is_supplier=True)
        cls.supplier_part_a = SupplierPart.objects.create(
            part=cls.part, supplier=cls.supplier_a, SKU="PRICE-A"
        )
        cls.supplier_part_b = SupplierPart.objects.create(
            part=cls.part, supplier=cls.supplier_b, SKU="PRICE-B"
        )
        cls.supplier_break_a1 = SupplierPriceBreak.objects.create(
            part=cls.supplier_part_a, quantity=1, price=5
        )
        cls.supplier_break_a100 = SupplierPriceBreak.objects.create(
            part=cls.supplier_part_a, quantity=100, price=3
        )
        cls.supplier_break_b1 = SupplierPriceBreak.objects.create(
            part=cls.supplier_part_b, quantity=1, price=4
        )

        cls.sale_break = PartSellPriceBreak.objects.create(
            part=cls.part, quantity=10, price=20
        )
        cls.internal_break = PartInternalPriceBreak.objects.create(
            part=cls.part, quantity=1, price=7
        )

        cls.no_access_user = get_user_model().objects.create_user(
            username="pricing_no_access",
            password="password",
            email="pricing-no-access@example.org",
        )

    def _as(self, user):
        context.set_current_user(user)
        self.addCleanup(context.set_current_user, None)

    @staticmethod
    def _pks(result: dict) -> list[int]:
        return [row["pk"] for row in result["results"]]

    async def test_get_part_pricing(self):
        self._as(self.user)

        result = await get_part_pricing(self.part.pk)

        for key in ("overall_min", "overall_max", "supplier_price_min", "updated"):
            self.assertIn(key, result)

    async def test_get_part_pricing_for_unpriced_part_does_not_write(self):
        """Core returns an unsaved PartPricing for a part that has never been
        priced - all nulls, not an error, and reading must not create one.
        """
        self._as(self.user)
        count = sync_to_async(PartPricing.objects.filter(part=self.unpriced_part).count)
        before = await count()

        result = await get_part_pricing(self.unpriced_part.pk)

        self.assertIsNone(result["overall_min"])
        self.assertIsNone(result["overall_max"])
        self.assertEqual(await count(), before)

    async def test_get_part_pricing_for_missing_part_raises(self):
        self._as(self.user)

        with self.assertRaises(ToolError):
            await get_part_pricing(999999)

    async def test_sale_price_breaks(self):
        self._as(self.user)

        listed = await list_part_sale_price_breaks(part=self.part.pk)
        self.assertEqual(self._pks(listed), [self.sale_break.pk])

        detail = await get_part_sale_price_break(self.sale_break.pk)
        self.assertEqual(detail["part"], self.part.pk)
        self.assertEqual(float(detail["quantity"]), 10)
        self.assertEqual(float(detail["price"]), 20)
        self.assertIn("price_currency", detail)

    async def test_internal_price_breaks(self):
        self._as(self.user)

        listed = await list_part_internal_price_breaks(part=self.part.pk)
        self.assertEqual(self._pks(listed), [self.internal_break.pk])

        detail = await get_part_internal_price_break(self.internal_break.pk)
        self.assertEqual(float(detail["price"]), 7)

    async def test_supplier_price_breaks_by_base_part_compare_suppliers(self):
        """`part` is the base Part - mapped to core's base_part filter, since
        core's own `part` filter on this endpoint means the SupplierPart.
        """
        self._as(self.user)

        listed = await list_supplier_price_breaks(part=self.part.pk, ordering="price")

        self.assertEqual(
            self._pks(listed),
            [
                self.supplier_break_a100.pk,
                self.supplier_break_b1.pk,
                self.supplier_break_a1.pk,
            ],
        )

    async def test_supplier_price_breaks_by_supplier_part_and_supplier(self):
        self._as(self.user)

        by_supplier_part = await list_supplier_price_breaks(
            supplier_part=self.supplier_part_b.pk
        )
        self.assertEqual(self._pks(by_supplier_part), [self.supplier_break_b1.pk])

        by_supplier = await list_supplier_price_breaks(supplier=self.supplier_a.pk)
        self.assertEqual(
            set(self._pks(by_supplier)),
            {self.supplier_break_a1.pk, self.supplier_break_a100.pk},
        )

    async def test_get_supplier_price_break_with_supplier_detail(self):
        """supplier_detail is an optional field - it must work on the detail
        tool too, not just the list.
        """
        self._as(self.user)

        plain = await get_supplier_price_break(self.supplier_break_b1.pk)
        self.assertNotIn("supplier_detail", plain)

        detailed = await get_supplier_price_break(
            self.supplier_break_b1.pk, filters={"supplier_detail": True}
        )
        self.assertEqual(detailed["supplier_detail"]["name"], "Supplier B")

    async def test_unauthorized_user_cannot_access_pricing(self):
        self._as(self.no_access_user)

        calls = [
            get_part_pricing(self.part.pk),
            list_part_sale_price_breaks(),
            get_part_sale_price_break(self.sale_break.pk),
            list_part_internal_price_breaks(),
            get_part_internal_price_break(self.internal_break.pk),
            list_supplier_price_breaks(),
            get_supplier_price_break(self.supplier_break_a1.pk),
        ]
        for call in calls:
            with self.subTest(call=call.__qualname__), self.assertRaises(ToolError):
                await call

    @unittest.skipUnless(
        HAS_PRICING_ROLE, "The pricing role exists from InvenTree 1.7.0"
    )
    async def test_part_role_alone_does_not_grant_pricing(self):
        """From InvenTree 1.7.0, part pricing needs the separate 'pricing'
        role - 'part.view' alone must neither show nor allow the pricing
        tools. Supplier price breaks follow 'purchase_order', not 'pricing'.
        """
        part_only_user = await sync_to_async(get_user_model().objects.create_user)(
            username="pricing_part_only", password="password"
        )
        group = await sync_to_async(Group.objects.create)(name="pricing-part-only")
        await sync_to_async(part_only_user.groups.add)(group)
        for role in ("part.view", "purchase_order.view"):
            await sync_to_async(self.assignRole)(role=role, group=group)
        self._as(part_only_user)

        names = await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )
        self.assertNotIn("get_part_pricing", names)
        self.assertNotIn("list_part_sale_price_breaks", names)
        self.assertNotIn("list_part_internal_price_breaks", names)
        self.assertIn("list_supplier_price_breaks", names)

        with self.assertRaises(ToolError):
            await get_part_pricing(self.part.pk)
        with self.assertRaises(ToolError):
            await list_part_sale_price_breaks()

    async def test_role_holder_sees_pricing_tools(self):
        self._as(self.user)

        names = await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )
        for name in (
            "get_part_pricing",
            "list_part_sale_price_breaks",
            "get_part_internal_price_break",
            "list_supplier_price_breaks",
        ):
            self.assertIn(name, names)

    def test_describe_filters_covers_pricing_resources(self):
        # Sync, like DescribeFiltersTest - pure metadata introspection.
        self.assertIn("price", describe_filters("sale_price_break")["ordering_fields"])
        self.assertIn(
            "price", describe_filters("internal_price_break")["ordering_fields"]
        )

        supplier = describe_filters("supplier_price_break")
        self.assertIn("base_part", supplier["filters"])
        self.assertIn("supplier_detail", supplier["optional_fields"])

        # Detail-only resource (no list tool): nothing to search, filter or
        # sort - not the serializer-field ordering fallback list views get.
        pricing = describe_filters("part_pricing")
        self.assertEqual(pricing["search_fields"], [])
        self.assertEqual(pricing["ordering_fields"], [])
        self.assertEqual(pricing["filters"], {})

    def test_resolve_view_moved_falls_back_to_the_next_module(self):
        """Pricing views live in pricing.api from InvenTree 1.7.0 and in
        part.api before it. Simulates the reverse order on this core: a
        candidate module that doesn't have the class is skipped silently.
        """
        expected = view_resolution.resolve_view_moved(
            "PartPricingDetail", PRICING_VIEW_MODULES
        )
        self.assertIsNotNone(expected)

        with patch.object(view_resolution.logger, "warning") as warning:
            resolved = view_resolution.resolve_view_moved(
                "PartPricingDetail", ("stock.api", *PRICING_VIEW_MODULES)
            )

        self.assertIs(resolved, expected)
        warning.assert_not_called()

    def test_resolve_view_moved_returns_none_when_no_module_has_it(self):
        before = set(view_resolution._unresolved_moved)
        self.addCleanup(view_resolution._unresolved_moved.clear)
        self.addCleanup(view_resolution._unresolved_moved.update, before)

        with patch.object(view_resolution.logger, "warning") as warning:
            first = view_resolution.resolve_view_moved(
                "NoSuchPricingView", ("stock.api", "no_such_module.api")
            )
            second = view_resolution.resolve_view_moved(
                "NoSuchPricingView", ("stock.api", "no_such_module.api")
            )

        self.assertIsNone(first)
        self.assertIsNone(second)
        # Logged once, then cached.
        warning.assert_called_once()

    def test_pricing_urls_match_the_resolved_module(self):
        """The URL passed to call_view() follows whichever module the view
        came from - the endpoints moved along with the classes.
        """
        _, in_pricing_app = _pricing_view("PartPricingDetail")
        self.assertEqual(
            in_pricing_app, HAS_PRICING_ROLE, "pricing app and role arrived together"
        )

        self.assertEqual(_part_pricing_path(5, True), "/api/pricing/part/5/")
        self.assertEqual(_part_pricing_path(5, False), "/api/part/5/pricing/")


class TemplateToolTest(InvenTreeTestCase):
    """Report/label template tools (tools/templates.py).

    Template reads need no role - core's IsStaffOrReadOnlyScope lets any
    authenticated user read them - so cls.user deliberately holds none. For
    OAuth2, reads need the general 'g:read' scope ('a:staff' is only for
    writes).
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        part = Part.objects.create(name="Template Test Part", description="x")
        cls.location = StockLocation.objects.create(name="Template Test Location")
        cls.item_in_location = StockItem.objects.create(
            part=part, quantity=1, location=cls.location
        )
        cls.item_elsewhere = StockItem.objects.create(part=part, quantity=1)

        # Only applies to stock items in cls.location (see the template's
        # own `filters` field) - what the `items` argument checks against.
        cls.located_label = LabelTemplate.objects.create(
            name="MCP located stock label",
            description="Only for stock in the test location",
            model_type="stockitem",
            filters=f"location={cls.location.pk}",
            template=ContentFile("<p>{{ item.pk }}</p>", name="mcp_located.html"),
            width=50,
            height=20,
        )
        cls.any_stock_label = LabelTemplate.objects.create(
            name="MCP any stock label",
            description="For any stock item",
            model_type="stockitem",
            template=ContentFile("<p>{{ item.pk }}</p>", name="mcp_any.html"),
        )
        cls.location_label = LabelTemplate.objects.create(
            name="MCP location label",
            description="For locations",
            model_type="stocklocation",
            template=ContentFile("<p>{{ location.pk }}</p>", name="mcp_loc.html"),
        )
        cls.report = ReportTemplate.objects.create(
            name="MCP stock report",
            description="A report for MCP tests",
            model_type="stockitem",
            landscape=True,
            template=ContentFile("<p>{{ item.pk }}</p>", name="mcp_report.html"),
        )

        app, _ = Application.objects.get_or_create(
            name="mcp-template-test-app",
            defaults={
                "client_type": "confidential",
                "authorization_grant_type": "client-credentials",
                "user": cls.user,
            },
        )
        expires = timezone.now() + datetime.timedelta(hours=1)
        cls.oauth2_token_general_read = AccessToken.objects.create(
            user=cls.user,
            application=app,
            token="mcp-template-test-g-read",
            expires=expires,
            scope="g:read",
        )
        # Narrowly scoped to parts only - no general read scope.
        cls.oauth2_token_part_only = AccessToken.objects.create(
            user=cls.user,
            application=app,
            token="mcp-template-test-part-only",
            expires=expires,
            scope="r:view:part r:view:build",
        )

    def setUp(self):
        super().setUp()
        self._as(self.user)

    def _as(self, user, oauth2_token=None):
        context.set_current_user(user, oauth2_token=oauth2_token)
        self.addCleanup(context.set_current_user, None)

    @staticmethod
    def _names(result: dict) -> set[str]:
        return {row["name"] for row in result["results"]}

    async def test_list_report_templates(self):
        result = await list_report_templates(search="MCP stock report")

        self.assertEqual(result["count"], 1)
        [row] = result["results"]
        self.assertEqual(row["pk"], self.report.pk)
        self.assertEqual(row["model_type"], "stockitem")
        self.assertTrue(row["landscape"])

    async def test_get_report_template(self):
        result = await get_report_template(self.report.pk)

        self.assertEqual(result["name"], "MCP stock report")
        # The template's source file is referenced, not inlined.
        self.assertIn("mcp_report", result["template"])

    async def test_get_missing_report_template_raises(self):
        with self.assertRaises(ToolError):
            await get_report_template(999999)

    async def test_list_label_templates_by_model_type(self):
        result = await list_label_templates(model_type="stocklocation")

        self.assertIn("MCP location label", self._names(result))
        self.assertNotIn("MCP any stock label", self._names(result))

    async def test_get_label_template(self):
        result = await get_label_template(self.located_label.pk)

        self.assertEqual(result["name"], "MCP located stock label")
        self.assertEqual(result["width"], 50)
        self.assertEqual(result["height"], 20)
        self.assertEqual(result["filters"], f"location={self.location.pk}")

    async def test_items_returns_only_templates_matching_those_records(self):
        """`items` + `model_type` is how a client answers "which labels can I
        print for this stock item?" - a template's own `filters` must be
        applied to the given records, not just its model type.
        """
        matching = self._names(
            await list_label_templates(
                model_type="stockitem", items=[self.item_in_location.pk]
            )
        )
        self.assertIn("MCP located stock label", matching)
        self.assertIn("MCP any stock label", matching)

        not_matching = self._names(
            await list_label_templates(
                model_type="stockitem", items=[self.item_elsewhere.pk]
            )
        )
        self.assertNotIn("MCP located stock label", not_matching)
        self.assertIn("MCP any stock label", not_matching)

    async def test_items_without_model_type_is_rejected(self):
        """Core silently ignores `items` without `model_type` and returns
        every template - which would look like "all of these apply".
        """
        for tool in (list_label_templates, list_report_templates):
            with self.subTest(tool=tool.__name__), self.assertRaises(ToolError):
                await tool(items=[self.item_in_location.pk])

    def test_describe_filters_covers_template_resources(self):
        # Sync on purpose: the model_type filter's choices are computed with
        # a DB query, and the MCP SDK runs sync tools like describe_filters
        # in a worker thread - calling it from an async test's event loop
        # would trip Django's SynchronousOnlyOperation, which production
        # never does.
        for resource, extra_filter in (
            ("report_template", "landscape"),
            ("label_template", "enabled"),
        ):
            with self.subTest(resource=resource):
                result = describe_filters(resource)

                self.assertIn("model_type", result["filters"])
                self.assertIn(extra_filter, result["filters"])
                self.assertIn("name", result["search_fields"])

    async def test_describe_filters_via_mcp_runs_off_the_event_loop(self):
        """The same call as above, through the path a real tools/call takes.
        The SDK must run sync tools in a worker thread; if it ever ran them
        on the event loop, the DB-backed model_type choices would raise
        SynchronousOnlyOperation and describe_filters would fail here.
        """
        result = await mcp.call_tool("describe_filters", {"resource": "label_template"})

        self.assertIsInstance(result, CallToolResult)
        self.assertFalse(result.is_error, result.content)
        # describe_filters has no output schema, so its dict comes back as
        # JSON text content rather than structured_content.
        body = json.loads(result.content[0].text)
        choices = body["filters"]["model_type"]["choices"]
        self.assertIn("stockitem", choices)

    async def test_oauth2_token_without_read_scope_cannot_read_templates(self):
        """Core maps template reads to the general 'g:read' scope - a token
        scoped only to parts must not see or call the template tools.
        """
        self._as(self.user, oauth2_token=self.oauth2_token_part_only)

        names = await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )
        for name in (
            "list_report_templates",
            "get_report_template",
            "list_label_templates",
            "get_label_template",
        ):
            self.assertNotIn(name, names)

        with self.assertRaises(ToolError):
            await list_report_templates()

    async def test_oauth2_token_with_read_scope_can_read_templates(self):
        """Positive counterpart - 'g:read' is enough; neither staff status
        (cls.user isn't staff) nor the 'a:staff' scope is needed to read.
        """
        self._as(self.user, oauth2_token=self.oauth2_token_general_read)

        names = await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )
        self.assertIn("list_label_templates", names)
        self.assertIn("get_report_template", names)

        result = await list_label_templates(model_type="stocklocation")
        self.assertIn("MCP location label", self._names(result))


class ViewResolutionTest(unittest.TestCase):
    """resolve_view() must tolerate a missing/renamed view class - the case a
    mismatched InvenTree core version (relative to this plugin) produces -
    instead of letting ImportError/AttributeError escape, and must not
    re-attempt (or re-log) an import it already knows fails.
    """

    def setUp(self):
        super().setUp()
        # _unresolved is a module-level cache that deliberately persists for
        # the life of the process (see resolve_view's docstring) - tests
        # must isolate their own entries from it explicitly rather than
        # relying on it emptying itself between tests.
        before = set(view_resolution._unresolved)
        self.addCleanup(view_resolution._unresolved.clear)
        self.addCleanup(view_resolution._unresolved.update, before)

    def test_resolves_a_real_view_class(self):
        self.assertIs(view_resolution.resolve_view("part.api", "PartList"), PartList)

    def test_returns_none_for_a_class_that_does_not_exist(self):
        self.assertIsNone(view_resolution.resolve_view("part.api", "NotARealViewClass"))

    def test_returns_none_for_a_module_that_does_not_exist(self):
        self.assertIsNone(view_resolution.resolve_view("not.a.real.module", "Whatever"))

    def test_caches_a_failure_without_re_importing(self):
        with patch.object(
            view_resolution,
            "import_module",
            side_effect=ImportError("boom"),
        ) as mock_import:
            self.assertIsNone(view_resolution.resolve_view("some.fake.module", "X"))
            self.assertIsNone(view_resolution.resolve_view("some.fake.module", "X"))

        mock_import.assert_called_once()


class ResolveViewAnyTest(unittest.TestCase):
    """resolve_view_any() must fall back across a renamed-between-core-versions class.

    Covers the PurchaseOrderList/PurchaseOrderDetail ('stable') vs
    PurchaseOrderViewSet ('master', core PR #12317) case - tools/*.py can't
    hardcode either name alone without breaking on the other core version.
    """

    def setUp(self):
        super().setUp()
        # Same isolation reasoning as ViewResolutionTest.setUp - this cache
        # persists for the life of the process (see resolve_view_any's
        # docstring), so tests must not leak entries into each other.
        before = set(view_resolution._unresolved_any)
        self.addCleanup(view_resolution._unresolved_any.clear)
        self.addCleanup(view_resolution._unresolved_any.update, before)

    def test_resolves_the_first_candidate_that_exists(self):
        self.assertIs(
            view_resolution.resolve_view_any(
                "part.api", ["PartList", "NotARealViewClass"]
            ),
            PartList,
        )

    def test_falls_back_to_a_later_candidate(self):
        self.assertIs(
            view_resolution.resolve_view_any(
                "part.api", ["NotARealViewClass", "PartList"]
            ),
            PartList,
        )

    def test_returns_none_when_no_candidate_exists(self):
        self.assertIsNone(
            view_resolution.resolve_view_any(
                "part.api", ["NotARealViewClass", "AlsoNotReal"]
            )
        )

    def test_returns_none_for_a_module_that_does_not_exist(self):
        self.assertIsNone(
            view_resolution.resolve_view_any("not.a.real.module", ["Whatever"])
        )

    def test_caches_a_total_failure_without_re_importing(self):
        with patch.object(
            view_resolution,
            "import_module",
            side_effect=ImportError("boom"),
        ) as mock_import:
            self.assertIsNone(
                view_resolution.resolve_view_any("some.fake.module", ["X", "Y"])
            )
            self.assertIsNone(
                view_resolution.resolve_view_any("some.fake.module", ["X", "Y"])
            )

        mock_import.assert_called_once()


class MakeWebLinkTest(unittest.TestCase):
    """discovery._build_web_link() must build the right InvenTree web-UI URL, and know when not to.

    Exercises the sync helper directly rather than the registered async
    make_web_link() tool - same reasoning as ViewResolutionTest testing
    resolve_view() directly: this needs no MCP/DB fixtures, just the plain
    function ToolError.
    """

    def test_raises_for_a_resource_with_no_standalone_page(self):
        with self.assertRaises(ToolError):
            discovery._build_web_link("purchase_order_line", 1)

    def test_returns_an_error_message_without_a_configured_base_url(self):
        with patch("InvenTree.helpers_model.get_base_url", return_value=""):
            result = discovery._build_web_link("part", 5)
            self.assertIsNone(result["web_url"])
            self.assertIn("error", result)

    def test_returns_an_error_message_on_a_core_version_mismatch(self):
        # Setting a module to None in sys.modules is what actually forces
        # ImportError out of a `from X import Y` statement - patching an
        # attribute on the already-imported module (as
        # test_returns_an_error_message_without_a_configured_base_url does
        # above) can't simulate that, since the `from` import itself would
        # still succeed.
        with patch.dict(sys.modules, {"InvenTree.helpers": None}):
            result = discovery._build_web_link("part", 5)
            self.assertIsNone(result["web_url"])
            self.assertIn("error", result)

    def test_builds_the_expected_url_per_resource(self):
        with patch("InvenTree.helpers_model.get_base_url", return_value="http://x/"):
            cases = {
                "part": (5, "http://x/web/part/5"),
                "category": (2, "http://x/web/part/category/2"),
                "stock": (7, "http://x/web/stock/item/7"),
                "location": (3, "http://x/web/stock/location/3"),
                "purchase_order": (9, "http://x/web/purchasing/purchase-order/9"),
                "supplier_part": (4, "http://x/web/purchasing/supplier-part/4"),
                "manufacturer_part": (
                    6,
                    "http://x/web/purchasing/manufacturer-part/6",
                ),
                # The generic 'company/{pk}' route, not core's own Company.
                # get_absolute_url() - see _WEB_LINK_PATHS's comment for why.
                "company": (8, "http://x/web/company/8"),
                "sales_order": (1, "http://x/web/sales/sales-order/1"),
                "return_order": (10, "http://x/web/sales/return-order/10"),
                "build_order": (11, "http://x/web/manufacturing/build-order/11"),
            }
            for resource, (pk, expected) in cases.items():
                self.assertEqual(
                    discovery._build_web_link(resource, pk)["web_url"],
                    expected,
                    resource,
                )


class CallViewImportSafetyTest(InvenTreeTestCase):
    """call_view(None, ...) must raise a clean ToolError, not an AttributeError.

    Exercises the case every tools/*.py call site hits when
    view_resolution.resolve_view() couldn't import a tool's underlying view
    class - proxy.call_view() is the one place that's turned into the same
    ToolError contract every other call_view() failure already has, rather
    than requiring each of the ~50 call sites to check for None themselves.
    """

    async def test_call_view_rejects_a_missing_view_class(self):
        with self.assertRaises(ToolError) as cm:
            await call_view(None, "GET", "/api/part/")

        self.assertIn("unavailable", str(cm.exception).lower())


class OutputSchemaTest(InvenTreeTestCase):
    """Verify tool output schemas are derived from the real serializers, not left blank.

    Without output_schemas.apply(), MCPServer can't derive a schema from our
    tools' `-> dict` return annotation and reports outputSchema: null - see
    schema_introspection.py / output_schemas.py for why and how.
    """

    roles: ClassVar[list[str]] = ["part.view"]

    def test_serializer_schema_maps_common_field_types(self):
        schema = serializer_schema(PartSerializer)
        props = schema["properties"]

        # Every concrete type is nullable, even when DRF's allow_null says
        # False - see schema_introspection.py's _field_schema() for why
        # allow_null can't be trusted for this (it governs input validation,
        # not what to_representation() can actually emit).
        self.assertEqual(props["active"]["type"], ["boolean", "null"])
        self.assertEqual(props["description"]["type"], ["string", "null"])
        self.assertEqual(props["category"]["type"], ["integer", "null"])

    def test_choice_field_with_integer_choices_allows_non_string_json_types(self):
        """Regression test for a real bug found via a live sweep of every list/get tool.

        `_field_schema()` used to map every ChoiceField to `{"type": "string"}`
        unconditionally, but a ChoiceField's actual runtime JSON type depends
        on its *choices*, not its field class - InvenTree has plenty of
        integer-keyed choice fields (custom status codes via
        generic.states.fields.CustomChoiceField, a ChoiceField subclass) that
        serialize as JSON numbers. `BuildSerializer.status_custom_key` broke
        `jsonschema.validate()` live ("20 is not of type 'string', 'null'")
        under the old mapping.
        """
        schema = serializer_schema(BuildSerializer)
        self.assertIn("integer", schema["properties"]["status_custom_key"]["type"])

    def test_decimal_field_allows_string_or_number(self):
        """Regression test for a real bug found via the same live sweep as above.

        DRF's plain `DecimalField` defaults to `coerce_to_string=True`
        (nothing in this codebase overrides the global
        `COERCE_DECIMAL_TO_STRING` setting) and serializes as a JSON string -
        but `InvenTree.serializers.InvenTreeMoneySerializer` (used for every
        money field) is *also* a `DecimalField` subclass that explicitly
        overrides `to_representation()` to return a float instead.
        `isinstance()` can't tell the two apart, so the schema has to accept
        both. `PartBriefSerializer.minimum_stock` (auto-generated, unlike
        `PartSerializer`'s own explicit `FloatField` override of the same
        name) broke `jsonschema.validate()` live ("'0.000000' is not of type
        'number', 'null'") under the old number-only mapping.
        """
        schema = serializer_schema(PartBriefSerializer)
        field_type = schema["properties"]["minimum_stock"]["type"]
        self.assertIn("string", field_type)
        self.assertIn("number", field_type)

    def test_nested_serializer_field_is_nullable(self):
        """Regression test for a real bug found via the same live sweep as above.

        Nested single-object serializer fields (e.g. `*_detail`) are
        commonly `None` in real responses - either the underlying FK is
        null, or (for OptionalField-based ones) the detail wasn't requested
        via an output option - but `_field_schema()`'s `BaseSerializer`
        branch didn't apply the same unconditional-nullable treatment as
        plain fields. `ProjectCodeSerializer.responsible_detail` (`None`
        whenever `responsible` isn't set) broke `jsonschema.validate()` live
        ("None is not of type 'object'") under the old mapping.
        """
        schema = serializer_schema(ProjectCodeSerializer)
        self.assertIn("null", schema["properties"]["responsible_detail"]["type"])

    def test_paginated_schema_wraps_results_array(self):
        schema = paginated_schema(PartSerializer)

        self.assertEqual(schema["properties"]["results"]["type"], "array")
        self.assertEqual(
            schema["properties"]["results"]["items"]["title"], "PartSerializer"
        )
        self.assertEqual(schema["required"], ["count", "next", "previous", "results"])

    async def test_registered_tools_report_output_schemas(self):
        """The live tool registry (as a real MCP client would see via tools/list) must have these attached."""
        tools = {tool.name: tool for tool in await mcp.list_tools()}

        self.assertIsNotNone(tools["list_parts"].output_schema)
        self.assertIn("results", tools["list_parts"].output_schema["properties"])

        self.assertIsNotNone(tools["get_part"].output_schema)
        self.assertIn("name", tools["get_part"].output_schema["properties"])

        self.assertIsNotNone(tools["list_purchase_orders"].output_schema)
        self.assertIsNotNone(tools["get_build_item"].output_schema)
        self.assertIsNotNone(tools["list_companies"].output_schema)
        self.assertIsNotNone(tools["get_supplier_part"].output_schema)
        self.assertIsNotNone(tools["list_return_orders"].output_schema)
        self.assertIsNotNone(tools["get_stock_tracking"].output_schema)
        self.assertIsNotNone(tools["list_project_codes"].output_schema)

    async def test_every_registered_tool_has_an_output_schema(self):
        """Guard against a new tool being added without a matching entry in output_schemas.py."""
        tools = await mcp.list_tools()

        missing = [
            tool.name
            for tool in tools
            if tool.name != "describe_filters" and tool.output_schema is None
        ]
        self.assertEqual(missing, [])

    async def test_call_tool_still_returns_real_data(self):
        """Regression test: declaring output_schema without a matching output_model breaks every real call.

        mcp.list_tools() (tested above) only exercises tool *listing* -
        MCPServer separately validates every actual result against
        fn_metadata.output_model when a tool is *called*
        (func_metadata.py's convert_result()), and raises
        "Output model must be set if output schema is defined" if a schema
        was attached with no model. Must go through mcp.call_tool() (not
        call the Python function directly) to exercise that path.
        """
        context.set_current_user(self.user)
        self.addCleanup(context.set_current_user, None)

        result = await mcp.call_tool("list_parts", {"limit": 1})

        # call_tool() returns a CallToolResult once an output_model is
        # attached (mcp 1.x returned a bare (content_blocks,
        # structured_content) tuple instead).
        self.assertIsInstance(result, CallToolResult)
        self.assertFalse(result.is_error)
        self.assertIn("results", result.structured_content)

    async def test_output_schema_accepts_real_nullable_field_values(self):
        """Regression test for a real bug found via a live trial run, not a hypothetical.

        `mcp.call_tool()` (used above) only exercises MCPServer's *permissive*
        output_model validation (func_metadata.py's convert_result()). mcp 1.x
        additionally ran a second, strict validation for every real request
        over HTTP - `jsonschema.validate(instance=structured_content,
        schema=tool.outputSchema)` inside mcp.server.lowlevel.server.py's
        call_tool handler - but mcp 2.0's rewrite dropped that path entirely
        (verified against the installed `mcp` package: a deliberately
        schema-violating structured result now comes back as
        `is_error=False`, not rejected). This test therefore validates our
        *declared* schema by hand instead, via jsonschema.validate() below -
        it's the only thing left enforcing that outputSchema actually
        describes what tools return. DRF's `allow_null` (what
        schema_introspection.py used to key off of) does NOT reliably predict
        what to_representation() can emit: PartSerializer declares IPN with
        allow_null=False, but Part.IPN is a nullable CharField - a real part
        with IPN=None broke every list_parts call with more than one page of
        real data ("None is not of type 'string'"), reproduced live against
        the running dev server, not just in a unit test. See
        schema_introspection.py's _field_schema().
        """
        context.set_current_user(self.user)
        self.addCleanup(context.set_current_user, None)

        part_with_null_ipn = await sync_to_async(Part.objects.create)(
            name="Null IPN Part",
            description="Regression fixture for null IPN",
            IPN=None,
        )

        tool = mcp._tool_manager.get_tool("get_part")
        result = await get_part(part_with_null_ipn.pk)

        self.assertIsNone(result["IPN"])
        jsonschema.validate(instance=result, schema=tool.output_schema)

    def test_format_constrained_fields_allow_blank_string(self):
        """`jsonschema.validate()` without a `format_checker` doesn't enforce
        `format` at all - some MCP clients do. DRF's `allow_blank` fields
        commonly emit `""` as their "not set" sentinel, and `""` never
        matches a format assertion like `uri`/`email`/`date`.
        """
        schema = serializer_schema(PartSerializer)
        checker = jsonschema.FormatChecker()

        for value in (None, "", "https://example.com/datasheet.pdf"):
            jsonschema.validate(
                instance=value,
                schema=schema["properties"]["link"],
                format_checker=checker,
            )

        # FileField/ImageField serialize as a server-relative media path, not
        # an absolute URI - "uri-reference" (not "uri") is required for this
        # to validate at all, blank or not.
        jsonschema.validate(
            instance="/media/part_images/0402.jpg",
            schema=schema["properties"]["image"],
            format_checker=checker,
        )

    def test_datetime_field_has_no_format_assertion(self):
        """InvenTree's `REST_FRAMEWORK['DATETIME_FORMAT']` setting overrides
        DRF's default ISO-8601 output to `"%Y-%m-%d %H:%M"` for every
        `DateTimeField` - a declared `"format": "date-time"` would reject
        every real value under a client that enforces the format keyword.
        """
        schema = serializer_schema(PartSerializer)
        pricing_updated_schema = schema["properties"]["pricing_updated"]

        self.assertNotIn("format", pricing_updated_schema)
        jsonschema.validate(
            instance="2026-07-06 13:24",
            schema=pricing_updated_schema,
            format_checker=jsonschema.FormatChecker(),
        )


class DescribeFiltersTest(InvenTreeTestCase):
    """Verify describe_filters() reflects the real, live FilterSet definitions.

    No DB access or bound user needed - this is pure metadata introspection,
    same as the schema_introspection tests above.
    """

    def test_describe_filters_reflects_real_filterset(self):
        result = describe_filters("part")

        self.assertIn("name", result["search_fields"])
        self.assertIn("is_variant", result["filters"])
        self.assertEqual(result["filters"]["is_variant"]["type"], "boolean")

    def test_describe_filters_covers_order_and_build_resources(self):
        for resource in (
            "purchase_order",
            "purchase_order_line",
            "sales_order",
            "sales_order_line",
            "sales_order_allocation",
            "build_order",
            "build_line",
            "build_item",
        ):
            result = describe_filters(resource)
            self.assertIn("filters", result)
            self.assertTrue(result["filters"])

        self.assertIn("outstanding", describe_filters("purchase_order")["filters"])
        self.assertIn("allocated", describe_filters("sales_order_line")["filters"])
        self.assertIn("build", describe_filters("build_line")["filters"])

    def test_describe_filters_covers_company_catalog_resources(self):
        for resource in (
            "company",
            "contact",
            "address",
            "manufacturer_part",
            "supplier_part",
        ):
            result = describe_filters(resource)
            self.assertTrue(result["filters"])

        self.assertIn("is_supplier", describe_filters("company")["filters"])
        self.assertIn("has_stock", describe_filters("supplier_part")["filters"])

    def test_describe_filters_covers_bom_resources(self):
        result = describe_filters("bom_item")
        self.assertIn("inherited", result["filters"])
        self.assertIn("uses", result["filters"])
        self.assertIn("allow_variants", result["filters"])

        self.assertEqual(
            describe_filters("bom_substitute")["filters"],
            {"part": {"type": "integer (id)"}, "bom_item": {"type": "integer (id)"}},
        )

    def test_describe_filters_covers_attachment_and_parameter_resources(self):
        attachment_filters = describe_filters("attachment")["filters"]
        self.assertIn("model_type", attachment_filters)
        self.assertIn("model_id", attachment_filters)
        self.assertIn("is_image", attachment_filters)

        parameter_filters = describe_filters("parameter")["filters"]
        self.assertIn("model_id", parameter_filters)
        self.assertIn("template", parameter_filters)

        template_filters = describe_filters("parameter_template")["filters"]
        self.assertIn("units", template_filters)
        self.assertIn("has_choices", template_filters)

    def test_describe_filters_covers_filterset_fields_shorthand(self):
        """Contact/AddressList use DRF's filterset_fields shorthand, not a full
        filterset_class - regression test for the model-field fallback in
        filter_introspection.py's _model_field_filters().
        """
        self.assertEqual(
            describe_filters("contact")["filters"],
            {"company": {"type": "integer (id)"}},
        )
        self.assertEqual(
            describe_filters("address")["filters"],
            {"company": {"type": "integer (id)"}},
        )

    def test_describe_filters_covers_return_order_resources(self):
        for resource in ("return_order", "return_order_line"):
            result = describe_filters(resource)
            self.assertTrue(result["filters"])

        self.assertIn("outstanding", describe_filters("return_order")["filters"])
        self.assertIn("received", describe_filters("return_order_line")["filters"])

    def test_describe_filters_covers_stock_history_resources(self):
        if StockItemTracking is not None:
            tracking_filters = describe_filters("stock_tracking")["filters"]
            self.assertIn("item", tracking_filters)
            self.assertIn("user", tracking_filters)

        result_filters = describe_filters("stock_test_result")["filters"]
        self.assertIn("template", result_filters)
        self.assertIn("result", result_filters)

    def test_describe_filters_covers_project_code(self):
        result = describe_filters("project_code")
        self.assertIn("code", result["search_fields"])

    def test_describe_filters_reports_optional_fields(self):
        """optional_fields must reflect the real `output_options` declared on
        the view, read live from InvenTree.fields.InvenTreeOutputOption -
        same "can't drift" guarantee as filters/search/ordering above.
        """
        optional_fields = describe_filters("stock")["optional_fields"]

        self.assertTrue(optional_fields["part_detail"]["default_included"])
        self.assertFalse(optional_fields["location_detail"]["default_included"])
        self.assertIn("supplier_part_detail", optional_fields)
        self.assertIn("tests", optional_fields)
        # Every option carries a human-readable description an agent can
        # show/reason about, not just the bare flag name.
        self.assertTrue(optional_fields["part_detail"]["description"])

    def test_describe_filters_optional_fields_empty_for_flat_resources(self):
        """Resources with no expandable relations (no `output_options`
        declared on the view) must report an empty dict, not raise.
        """
        for resource in (
            "company",
            "contact",
            "address",
            "bom_substitute",
            "attachment",
            "parameter",
            "parameter_template",
            "project_code",
        ):
            self.assertEqual(describe_filters(resource)["optional_fields"], {})

    def test_describe_filters_rejects_unknown_resource(self):
        with self.assertRaises(ToolError):
            describe_filters("not-a-real-resource")

    def test_describe_filters_rejects_unavailable_resource(self):
        """A known resource whose loader can't resolve its view class (e.g. a
        version mismatch between this plugin and the running InvenTree core
        - see view_resolution.resolve_view()) must raise a clean ToolError,
        not an AttributeError from treating None as a view class.
        """
        with (
            patch.dict(RESOURCE_LOADERS, {"part": lambda: None}),
            self.assertRaises(ToolError),
        ):
            describe_filters("part")

    def test_describe_filters_falls_back_to_default_ordering_fields(self):
        """BomItemSubstituteList doesn't declare `ordering_fields` at all - regression
        test for filter_introspection.py's _default_ordering_fields() fallback.

        Before this, describe_filterset() read `getattr(view_cls,
        'ordering_fields', None) or []`, which couldn't tell "not declared"
        apart from "declared empty" and reported zero ordering fields either
        way - even though `ordering=part` genuinely sorts the real API
        (DRF's OrderingFilter defaults to any readable serializer field when
        a view doesn't declare ordering_fields, it doesn't disable ordering).
        """
        ordering_fields = describe_filters("bom_substitute")["ordering_fields"]

        self.assertIn("part", ordering_fields)
        self.assertIn("bom_item", ordering_fields)
        # part_detail's own source is 'part' - must be deduped to a single
        # 'part' entry, not listed twice under two different field names.
        self.assertEqual(ordering_fields.count("part"), 1)

        # A view that *does* declare ordering_fields must be unaffected by
        # the fallback path.
        self.assertEqual(
            describe_filters("bom_item")["ordering_fields"][:1], ["can_build"]
        )


class DefaultOrderingFieldsTest(unittest.TestCase):
    """Direct unit tests for filter_introspection._default_ordering_fields()'s edge cases.

    Every real view wrapped by this plugin either declares `ordering_fields`
    explicitly or (BomItemSubstituteList, covered above via describe_filters)
    has a serializer that instantiates cleanly with no write_only/wildcard
    fields - so the defensive branches below (no serializer_class at all, a
    serializer that can't be bare-instantiated, write_only/source='*' fields
    to skip) aren't reachable through any currently-wrapped resource. Plain
    unittest.TestCase against synthetic fixtures, same pattern as
    ClampLimitTest/BuildQueryParamsTest below - no DB needed since this
    function only introspects a serializer class.
    """

    def test_view_without_serializer_class_returns_empty(self):
        class FakeView:
            pass

        self.assertEqual(_default_ordering_fields(FakeView), [])

    def test_serializer_that_cannot_be_bare_instantiated_fails_soft(self):
        class RequiresArgsSerializer:
            def __init__(self, *args, **kwargs):
                raise TypeError("this serializer needs constructor args")

        class FakeView:
            serializer_class = RequiresArgsSerializer

        self.assertEqual(_default_ordering_fields(FakeView), [])

    def test_serializer_assertion_error_fails_soft(self):
        class MisconfiguredSerializer:
            def __init__(self, *args, **kwargs):
                raise AssertionError("e.g. a ModelSerializer missing Meta.model")

        class FakeView:
            serializer_class = MisconfiguredSerializer

        self.assertEqual(_default_ordering_fields(FakeView), [])

    def test_write_only_and_wildcard_source_fields_are_excluded(self):
        class FakeField:
            def __init__(self, source, write_only=False):
                self.source = source
                self.write_only = write_only

        class FakeSerializer:
            def __init__(self):
                self.fields = {
                    "password": FakeField("password", write_only=True),
                    "computed": FakeField("*"),
                    "name": FakeField("name"),
                }

        class FakeView:
            serializer_class = FakeSerializer

        self.assertEqual(_default_ordering_fields(FakeView), ["name"])


@override_settings(PLUGIN_TESTING_SETUP=True)
class MCPTransportTest(InvenTreeTestCase):
    """HTTP-level regression tests for mcp_transport.py.

    Everything here was originally verified by hand (curl + the real mcp
    client SDK) while tracking down three separate bugs - see AGENTS.md's
    OAuth2 section (auth_exempt requirement, SessionAuthentication/CSRF
    interaction, request.body caching). None of that was a repeatable
    regression test until now - all the other tests in this file call tool
    functions directly and never touch MCPView.dispatch() at all.

    Must use Client(enforce_csrf_checks=True): Django's test Client disables
    CSRF checking entirely by default, which would silently mask the
    SessionAuthentication/CSRF bug this class specifically guards against
    (confirmed the hard way during development - the default Client made a
    since-fixed regression look like it was passing).
    """

    URL = "/plugin/inventree-mcp/mcp/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.api_token = _raw_api_token(
            ApiToken.objects.create(user=cls.user, name="transport-test-token")
        )

        app, _ = Application.objects.get_or_create(
            name="mcp-transport-test-app",
            defaults={
                "client_type": "confidential",
                "authorization_grant_type": "client-credentials",
                "user": cls.user,
            },
        )
        cls.oauth2_token = AccessToken.objects.create(
            user=cls.user,
            application=app,
            token="mcp-transport-test-token",
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope="g:read",
        ).token

        registry.reload_plugins(full_reload=True, collect=True)
        registry.set_plugin_state("inventree-mcp", True)

    @staticmethod
    def _initialize_body() -> str:
        return json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0.1"},
            },
        })

    def _post(self, client: Client | None = None, **headers) -> Any:
        client = client or Client(enforce_csrf_checks=True)
        return client.post(
            self.URL,
            data=self._initialize_body(),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
            **headers,
        )

    @staticmethod
    def _list_tools_body() -> str:
        return json.dumps({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/list",
            "params": {},
        })

    def _list_tools(self, client: Client | None = None, **headers) -> Any:
        client = client or Client(enforce_csrf_checks=True)
        return client.post(
            self.URL,
            data=self._list_tools_body(),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
            **headers,
        )

    def test_unauthenticated_request_rejected_by_default(self):
        """REQUIRE_AUTH defaults to True - no credential must be cleanly rejected, not crash."""
        response = self._post()

        self.assertEqual(response.status_code, 401)
        self.assertIn("error", json.loads(response.content))

    def test_invalid_credential_rejected(self):
        """A malformed/unknown token must be rejected cleanly, not crash the view."""
        response = self._post(HTTP_AUTHORIZATION="Token not-a-real-token")

        self.assertEqual(response.status_code, 401)

    def test_session_only_auth_is_rejected(self):
        """SessionAuthentication is deliberately excluded (see AGENTS.md) - a logged-in
        browser session alone, with no Token/Basic/OAuth2 credential, must not
        authenticate this endpoint.
        """
        client = Client(enforce_csrf_checks=True)
        client.login(username=self.username, password=self.password)

        response = self._post(client=client)

        self.assertEqual(response.status_code, 401)

    def test_api_token_auth_succeeds(self):
        response = self._post(HTTP_AUTHORIZATION=f"Token {self.api_token}")

        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertEqual(body["result"]["serverInfo"]["name"], "InvenTree MCP")

    def _post_no_slash(self, **headers) -> Any:
        return Client(enforce_csrf_checks=True).post(
            self.URL.rstrip("/"),
            data=self._initialize_body(),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
            **headers,
        )

    def test_url_without_trailing_slash_is_served(self):
        """Regression test for inventree-mcp#62.

        Clients such as the claude.ai custom connector drop the trailing
        slash. ".../mcp" used to fall through to core's /plugin/ catch-all,
        which isn't CSRF-exempt, so a POST failed with 403 "CSRF verification
        failed" even with a valid token. It must be served directly - not
        redirected, since clients don't reliably re-POST across a redirect.
        """
        for label, auth in (
            ("token", f"Token {self.api_token}"),
            ("oauth2", f"Bearer {self.oauth2_token}"),
        ):
            with self.subTest(auth=label):
                response = self._post_no_slash(HTTP_AUTHORIZATION=auth)

                self.assertEqual(response.status_code, 200)
                body = json.loads(response.content)
                self.assertEqual(body["result"]["serverInfo"]["name"], "InvenTree MCP")

    def test_url_without_trailing_slash_still_requires_auth(self):
        """The no-slash route must be the same MCPView, with the same
        REQUIRE_AUTH gate - not a weaker alias, and not core's CSRF 403.
        """
        response = self._post_no_slash()

        self.assertEqual(response.status_code, 401)
        self.assertIn("error", json.loads(response.content))

    def test_named_route_still_reverses_to_trailing_slash(self):
        """The extra route is unnamed, so reverse() - and the server card,
        which advertises the reversed URL - keeps the canonical "mcp/".
        """
        self.assertEqual(reverse("plugin:inventree-mcp:mcp-endpoint"), self.URL)

    def test_oauth2_bearer_auth_succeeds(self):
        """Regression guard for three separate bugs at once - see class docstring.

        Any one of them regressing changes this specific outcome:
        - auth_exempt missing -> 401 before dispatch() ever runs.
        - SessionAuthentication not excluded -> 403 "CSRF Failed: CSRF cookie not set."
        - request.body not cached before initialize_request() -> 500 RawPostDataException.
        """
        response = self._post(HTTP_AUTHORIZATION=f"Bearer {self.oauth2_token}")

        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertEqual(body["result"]["serverInfo"]["name"], "InvenTree MCP")

    def test_hop_by_hop_response_headers_are_stripped(self):
        """Regression test for _HOP_BY_HOP_HEADERS in mcp_transport.py.

        The ASGI session manager can emit hop-by-hop headers (RFC 7230 6.1) -
        e.g. "Connection" - as part of its response, which WSGI servers like
        the stdlib `runserver` reject outright since only the server itself
        is allowed to control connection handling. Patches
        StreamableHTTPSessionManager.handle_request directly (rather than
        relying on the real MCP protocol to happen to emit one) so this
        doesn't depend on the session manager's internals continuing to
        produce a hop-by-hop header on some particular request shape.
        """

        async def fake_handle_request(self, scope, receive, send):
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"connection", b"keep-alive"),
                ],
            })
            await send({
                "type": "http.response.body",
                "body": b'{"jsonrpc": "2.0", "id": 1, "result": {}}',
            })

        with patch(
            "mcp.server.streamable_http_manager.StreamableHTTPSessionManager"
            ".handle_request",
            new=fake_handle_request,
        ):
            response = self._post(HTTP_AUTHORIZATION=f"Token {self.api_token}")

        self.assertEqual(response.status_code, 200)
        self.assertNotIn("Connection", response)
        self.assertEqual(response["Content-Type"], "application/json")

    def test_tools_list_over_http_is_filtered_by_permission(self):
        """End-to-end regression test for tool_visibility.apply()'s wiring into
        the real low-level server.

        ToolVisibilityTest (elsewhere in this file) already covers
        visible_tool_names() directly, but that alone doesn't prove the
        override actually reaches a real client's tools/list request over the
        wire, rather than only affecting some MCPServer-level helper a real
        request never touches - exactly the "tested via mcp.call_tool() isn't
        tested for real" distinction this codebase has been bitten by before
        (see AGENTS.md's Output schemas section).

        cls.user has zero roles here (MCPTransportTest.roles is never set -
        see UserMixin's default), so only the ungated tools should appear.
        """
        response = self._list_tools(HTTP_AUTHORIZATION=f"Token {self.api_token}")

        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        names = {tool["name"] for tool in body["result"]["tools"]}

        self.assertIn("describe_filters", names)
        self.assertIn("list_project_codes", names)
        self.assertNotIn("list_parts", names)
        self.assertNotIn("list_purchase_orders", names)

    def _assert_method_not_allowed(self, response: Any) -> None:
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "POST")
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertIn("error", json.loads(response.content))

    def test_get_sse_stream_returns_405(self):
        """Regression test for inventree-mcp#63.

        The transport is stateless, so there is no server-to-client GET
        stream. Before the fix a GET with Accept: text/event-stream got an
        empty "200 text/event-stream" that closed at once, and the
        TypeScript SDK reconnected every second. Per the spec a server
        without a GET stream must answer 405 - which is also what makes
        that SDK stop asking.

        Goes through the real SDK session manager (no patching), so without
        the fix this reproduces the reported empty 200 SSE response.
        """
        response = Client(enforce_csrf_checks=True).get(
            self.URL,
            HTTP_ACCEPT="text/event-stream",
            HTTP_AUTHORIZATION=f"Token {self.api_token}",
        )

        self._assert_method_not_allowed(response)

    def test_get_returns_405_before_authentication(self):
        """The 405 must not depend on credentials: reconnecting clients
        shouldn't cost an authentication each time, and an unauthenticated
        GET must not be turned into a 401 that some clients treat as a cue
        to start an OAuth flow.
        """
        # Patched on DRF's APIView (MCPView inherits it unchanged) rather than
        # on MCPView itself: registry.reload_plugins(full_reload=True) can
        # re-import this plugin's modules, leaving a module-level MCPView
        # import pointing at a stale class the URLconf no longer serves.
        with patch.object(APIView, "perform_authentication") as mock_auth:
            response = Client(enforce_csrf_checks=True).get(
                self.URL, HTTP_ACCEPT="text/event-stream"
            )

        self._assert_method_not_allowed(response)
        mock_auth.assert_not_called()

    def test_delete_returns_405_with_post_only_allow_header(self):
        """No sessions in stateless mode, so DELETE is 405 too - and the
        Allow header must say POST only, not the SDK's "GET, POST, DELETE".
        """
        response = Client(enforce_csrf_checks=True).delete(
            self.URL, HTTP_AUTHORIZATION=f"Token {self.api_token}"
        )

        self._assert_method_not_allowed(response)

    def test_other_methods_return_405(self):
        client = Client(enforce_csrf_checks=True)

        for method in ("put", "patch"):
            with self.subTest(method=method):
                response = getattr(client, method)(
                    self.URL,
                    data=self._initialize_body(),
                    content_type="application/json",
                    HTTP_ACCEPT="application/json, text/event-stream",
                    HTTP_AUTHORIZATION=f"Token {self.api_token}",
                )

                self._assert_method_not_allowed(response)


@override_settings(PLUGIN_TESTING_SETUP=True)
class ToolLoggingTest(InvenTreeTestCase):
    """Verify MCP_LOG_TOOL_CALLS gates tool_logging.apply()'s real HTTP-level hook.

    Same "must prove it reaches the real low-level handler, not just some
    MCPServer-level helper a real request never touches" concern as
    MCPTransportTest.test_tools_list_over_http_is_filtered_by_permission
    above - tool_logging.apply() re-registers the low-level CallToolRequest
    handler, which mcp.call_tool() (used by every other tool-calling test in
    this file, e.g. OutputSchemaTest) deliberately bypasses - see
    tool_logging.py's module docstring for why.
    """

    URL = "/plugin/inventree-mcp/mcp/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.api_token = _raw_api_token(
            ApiToken.objects.create(user=cls.user, name="tool-logging-test-token")
        )

        registry.reload_plugins(full_reload=True, collect=True)
        registry.set_plugin_state("inventree-mcp", True)

    @staticmethod
    def _call_tool_body(name: str, arguments: dict[str, Any] | None = None) -> str:
        return json.dumps({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        })

    def _call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        return Client(enforce_csrf_checks=True).post(
            self.URL,
            data=self._call_tool_body(name, arguments),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
            HTTP_AUTHORIZATION=f"Token {self.api_token}",
        )

    def _enable_logging(self) -> None:
        plugin = registry.get_plugin("inventree-mcp")
        plugin.set_setting("MCP_LOG_TOOL_CALLS", True)
        self.addCleanup(plugin.set_setting, "MCP_LOG_TOOL_CALLS", False)

    def test_tool_call_is_not_logged_by_default(self):
        """MCP_LOG_TOOL_CALLS defaults to False - logging must be fully opt-in."""
        with patch("inventree_mcp.tool_logging.logger") as mock_logger:
            response = self._call_tool("list_project_codes")

        self.assertEqual(response.status_code, 200)
        mock_logger.info.assert_not_called()

    def test_successful_tool_call_is_logged_when_enabled(self):
        self._enable_logging()

        with patch("inventree_mcp.tool_logging.logger") as mock_logger:
            response = self._call_tool("list_project_codes", {"limit": 1})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(mock_logger.info.call_count, 2)

        start_args = mock_logger.info.call_args_list[0].args
        self.assertIn("list_project_codes", start_args)
        self.assertIn(self.username, start_args)

        end_args = mock_logger.info.call_args_list[1].args
        self.assertIn("succeeded", end_args[0])
        self.assertIn("list_project_codes", end_args)
        self.assertIn(self.username, end_args)

    def test_failed_tool_call_is_logged_when_enabled(self):
        """A ToolError (e.g. not found) must still be logged, not swallowed silently."""
        self._enable_logging()

        with patch("inventree_mcp.tool_logging.logger") as mock_logger:
            response = self._call_tool("get_project_code", {"project_code_id": 999_999})

        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertTrue(body["result"]["isError"])

        # Only the start line goes through .info - the completion line for a
        # failed call is logged at .warning instead (tool_logging.py's
        # `except` branch), a deliberate severity distinction from the
        # .info-only "succeeded" case above, so it can be filtered/alerted on
        # separately in real logs.
        self.assertEqual(mock_logger.info.call_count, 1)
        self.assertEqual(mock_logger.warning.call_count, 1)

        end_args = mock_logger.warning.call_args_list[0].args
        self.assertIn("failed", end_args[0])
        self.assertIn("get_project_code", end_args)


@override_settings(PLUGIN_TESTING_SETUP=True)
class ProxyRequestHostTest(InvenTreeTestCase):
    """Regression tests for issue #59: proxied requests must not use 'testserver'.

    proxy.call_view() builds its internal requests with APIRequestFactory -
    Django's *test* RequestFactory - whose default host is "testserver".
    Django's test runner quietly appends "testserver" to ALLOWED_HOSTS, so
    without overriding ALLOWED_HOSTS here these tests could never fail the
    way a production deployment did: DisallowedHost on any core code path
    that builds an absolute URL (e.g. pagination next/previous links), or
    "http://testserver/..." URLs in tool results once 'testserver' was
    allowed.
    """

    URL = "/plugin/inventree-mcp/mcp/"
    HOST = "inventree.example.com"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.api_token = _raw_api_token(
            ApiToken.objects.create(user=cls.user, name="proxy-host-test-token")
        )

        # More than one code, so a limit=1 list has a `next` page link -
        # built by DRF's pagination via request.build_absolute_uri().
        for code in ("HOST-A", "HOST-B"):
            ProjectCode.objects.create(code=code, description=code)

        registry.reload_plugins(full_reload=True, collect=True)
        registry.set_plugin_state("inventree-mcp", True)

    def _call_tool(self, name: str, arguments: dict[str, Any], **extra) -> Any:
        return Client(enforce_csrf_checks=True).post(
            self.URL,
            data=json.dumps({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            }),
            content_type="application/json",
            HTTP_ACCEPT="application/json, text/event-stream",
            HTTP_AUTHORIZATION=f"Token {self.api_token}",
            **extra,
        )

    def test_tool_call_uses_incoming_request_host_and_scheme(self):
        with override_settings(ALLOWED_HOSTS=[self.HOST]):
            response = self._call_tool(
                "list_project_codes",
                {"limit": 1},
                HTTP_HOST=self.HOST,
                secure=True,
            )

        self.assertEqual(response.status_code, 200)
        result = json.loads(response.content)["result"]
        self.assertFalse(result["isError"], result)

        envelope = result["structuredContent"]
        self.assertEqual(len(envelope["results"]), 1)
        self.assertTrue(
            envelope["next"].startswith(f"https://{self.HOST}/api/"), envelope["next"]
        )
        self.assertNotIn(b"testserver", response.content)

    async def test_call_view_without_request_falls_back_to_site_url(self):
        """No incoming request bound (e.g. a tool invoked directly) - use SITE_URL."""
        from common.api import ProjectCodeList

        context.set_current_user(self.user)
        self.addCleanup(context.set_current_user, None)

        with override_settings(
            ALLOWED_HOSTS=["site.example.com"], SITE_URL="https://site.example.com"
        ):
            body = await call_view(
                ProjectCodeList, "GET", "/api/project-code/", query_params={"limit": 1}
            )

        self.assertTrue(
            body["next"].startswith("https://site.example.com/api/"), body["next"]
        )

    def test_origin_kwargs_prefer_incoming_request_over_site_url(self):
        token = context.set_current_user(
            self.user, origin=("mcp.example.com:8443", False)
        )
        self.addCleanup(context.reset_current_user, token)

        with override_settings(SITE_URL="https://site.example.com"):
            self.assertEqual(
                _origin_request_kwargs(),
                {"HTTP_HOST": "mcp.example.com:8443", "secure": False},
            )


class PluginSettingsTest(InvenTreeTestCase):
    """Verify get_plugin_setting() fails safe - both REQUIRE_AUTH and MCP_READ_ONLY
    depend on this for their fail-*closed* (i.e. restrictive) behaviour, so "can't
    resolve the setting" must never quietly mean "unrestricted".
    """

    def test_returns_default_when_plugin_unresolvable(self):
        with patch.object(settings, "_get_plugin_instance", return_value=None):
            self.assertTrue(settings.get_plugin_setting("REQUIRE_AUTH"))
            self.assertTrue(settings.get_plugin_setting("MCP_READ_ONLY"))
            # The default parameter itself must be respected, not hardcoded True.
            self.assertFalse(settings.get_plugin_setting("REQUIRE_AUTH", default=False))

    def test_returns_default_when_setting_lookup_raises(self):
        class _BrokenPlugin:
            def get_setting(self, key):
                raise RuntimeError("simulated failure")

        with patch.object(
            settings, "_get_plugin_instance", return_value=_BrokenPlugin()
        ):
            self.assertTrue(settings.get_plugin_setting("REQUIRE_AUTH"))

    def test_returns_real_value_when_plugin_resolvable(self):
        with patch.object(settings, "_get_plugin_instance") as mock_get:
            mock_get.return_value.get_setting.return_value = False
            self.assertFalse(settings.get_plugin_setting("MCP_READ_ONLY"))


class ClampLimitTest(unittest.TestCase):
    """Direct unit tests for the pagination cap every list tool relies on.

    Exercised indirectly elsewhere (e.g. test_filters_cannot_bypass_limit_clamp
    above), but the boundary values themselves weren't asserted directly.
    """

    def test_non_positive_values_fall_back_to_default(self):
        self.assertEqual(clamp_limit(0), DEFAULT_LIMIT)
        self.assertEqual(clamp_limit(-5), DEFAULT_LIMIT)

    def test_values_within_range_pass_through_unchanged(self):
        self.assertEqual(clamp_limit(1), 1)
        self.assertEqual(clamp_limit(50), 50)
        self.assertEqual(clamp_limit(MAX_LIMIT), MAX_LIMIT)

    def test_values_above_max_are_capped(self):
        self.assertEqual(clamp_limit(MAX_LIMIT + 1), MAX_LIMIT)
        self.assertEqual(clamp_limit(10_000), MAX_LIMIT)


class BuildQueryParamsTest(unittest.TestCase):
    """Direct unit tests for the filters/limit/offset merge order.

    test_filters_cannot_bypass_limit_clamp (above) already covers this via a
    real tool call; this asserts the merge order itself in isolation.
    """

    def test_filters_merge_over_base(self):
        params = build_query_params(
            {"search": "x"}, {"active": True}, limit=10, offset=0
        )

        self.assertEqual(params["search"], "x")
        self.assertTrue(params["active"])

    def test_filters_cannot_override_pagination(self):
        params = build_query_params(
            {}, {"limit": 99_999, "offset": 500}, limit=10, offset=0
        )

        self.assertEqual(params["limit"], 10)
        self.assertEqual(params["offset"], 0)

    def test_none_filters_is_safe(self):
        params = build_query_params({"a": 1}, None, limit=5, offset=0)

        self.assertEqual(params, {"a": 1, "limit": 5, "offset": 0})


class ListToolDefaultLimitTest(InvenTreeTestCase):
    """Every list_* tool's own `limit` default must match DEFAULT_LIMIT, not just
    clamp_limit()'s fallback for the limit<=0 edge case.

    Each tools/*.py list_* function hardcodes its own `limit: int = ...`
    default in its signature - an agent that omits `limit` entirely never
    reaches clamp_limit()'s own DEFAULT_LIMIT fallback, it gets whatever
    that per-tool default is. ClampLimitTest only covers the shared
    fallback; this guards against one file's signature drifting back to the
    old default (25) while _common.DEFAULT_LIMIT and the rest stay at 100 -
    checked via each tool's registered input schema (what an MCP client
    actually sees), not by re-reading the source.
    """

    async def test_every_list_tool_defaults_limit_to_100(self):
        tools = await mcp.list_tools()
        list_tools = [tool for tool in tools if tool.name.startswith("list_")]

        # Sanity check the filter above actually caught something, so this
        # test can't silently pass by iterating over an empty list.
        self.assertGreater(len(list_tools), 20)

        wrong_defaults = {
            tool.name: tool.input_schema["properties"]["limit"].get("default")
            for tool in list_tools
            if tool.input_schema["properties"]["limit"].get("default") != DEFAULT_LIMIT
        }

        self.assertEqual(wrong_defaults, {})


@override_settings(PLUGIN_TESTING_SETUP=True)
class ServerCardTest(InvenTreeTestCase):
    """Regression tests for the MCP Server Card well-known endpoint (server_card.py).

    Implements SEP-2127 (https://github.com/modelcontextprotocol/modelcontextprotocol/pull/2127)

    Tests that the card is reachable and correctly shaped, and - separately, since
    the two are independent failure modes - that it's actually wired into
    WellKnownMixin (core.py's get_well_known_urls())
    """

    URL = "/plugin/inventree-mcp/server-card/"

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        registry.reload_plugins(full_reload=True, collect=True)
        registry.set_plugin_state("inventree-mcp", True)

    def test_server_card_is_reachable_without_authentication(self):
        """Discovery metadata only, no InvenTree data - unlike the real MCP
        endpoint (see MCPTransportTest.test_unauthenticated_request_rejected_by_default),
        this must not require a credential.
        """
        response = Client().get(self.URL)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")

    def test_server_card_matches_the_sep_2127_shape(self):
        response = Client().get(self.URL)
        card = response.json()

        self.assertEqual(card["$schema"], SERVER_CARD_SCHEMA)
        # Reverse-DNS namespace + "/" + server name, per the schema's pattern.
        self.assertRegex(card["name"], r"^[a-zA-Z0-9.-]+/[a-zA-Z0-9._-]+$")
        self.assertEqual(card["version"], PLUGIN_VERSION)

        [remote] = card["remotes"]
        self.assertEqual(remote["type"], "streamable-http")
        self.assertTrue(remote["url"].endswith("/plugin/inventree-mcp/mcp/"))
        self.assertEqual(
            remote["supportedProtocolVersions"], list(SUPPORTED_PROTOCOL_VERSIONS)
        )

    def test_build_server_card_resolves_a_real_absolute_mcp_url(self):
        """Direct unit test of build_server_card() - the request-scoped absolute
        URL building is the one part the HTTP-level tests above don't isolate.
        """
        response = Client().get(self.URL)
        card = build_server_card(response.wsgi_request)

        self.assertTrue(card["remotes"][0]["url"].startswith("http"))
        self.assertIn("/plugin/inventree-mcp/mcp/", card["remotes"][0]["url"])

    @override_settings(
        SITE_URL="http://testserver", CSRF_TRUSTED_ORIGINS=["http://testserver"]
    )
    def test_server_card_is_discoverable_via_the_well_known_index(self):
        """End-to-end regression test for InvenTreeMCP.get_well_known_urls() -
        proves the card is reachable via InvenTree's aggregated /.well-known/
        index (plugin/urls.py's wellknownindexview), the same mechanism the
        built-in InvenTreeWellKnown plugin uses for passkey-endpoints.

        The SITE_URL/CSRF_TRUSTED_ORIGINS override matches
        InvenTreeWellKnownTest.test_well_known_urls in InvenTree core -
        wellknownindexview's request.build_absolute_uri() rejects an
        untrusted host otherwise.
        """

        import django.urls.exceptions

        try:
            response = Client().get(reverse("well-known:index"))
        except django.urls.exceptions.NoReverseMatch:
            # Exit early, this version of the InvenTree server does not have the well-known index.
            return

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("mcp-server-card", data["well_known_urls"])
        self.assertTrue(data["well_known_urls"]["mcp-server-card"].endswith(self.URL))


class WellKnownCompatTest(unittest.TestCase):
    """Regression test for _well_known_compat.py's WellKnownMixin fallback.

    WellKnownMixin was added in inventree/InvenTree#12698 (merged to master,
    not yet in a "stable" release as of writing) - InvenTreeMCP must still
    import and load cleanly on InvenTree versions that don't provide it.
    Simulates that by deleting the real mixin from plugin.mixins and
    reloading the compat shim, rather than actually downgrading InvenTree.
    """

    def test_falls_back_to_a_blank_mixin_when_plugin_mixins_lacks_it(self):
        import plugin.mixins as plugin_mixins

        from . import _well_known_compat

        try:
            real_mixin = plugin_mixins.WellKnownMixin
        except AttributeError:
            # Exit early - the WellKnownMixin does not exist in this version of plugin.mixins
            return

        del plugin_mixins.WellKnownMixin
        try:
            reloaded = importlib.reload(_well_known_compat)

            self.assertIsNot(reloaded.WellKnownMixin, real_mixin)
            self.assertEqual(reloaded.WellKnownMixin().get_well_known_urls(), [])
        finally:
            plugin_mixins.WellKnownMixin = real_mixin
            importlib.reload(_well_known_compat)


@unittest.skipIf(AuditLogEntry is None, "audit log requires InvenTree 1.7.0+")
@override_settings(PLUGIN_TESTING_SETUP=True)
class AuditLogToolTest(InvenTreeTestCase):
    """Verify the audit log tools are restricted to staff users.

    Staff-only is enforced by the tools themselves (tools/audit_log.py), not
    just the core view - later core versions open the endpoint to any
    authenticated user, filtered by per-model view permission.

    cls.user is staff (InvenTreeTestCase default), with the 'part.view' role
    so it may also see entries for audited Part records.
    """

    roles: ClassVar[list[str]] = ["part.view"]

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.part = Part.objects.create(name="Audited Part", description="MCP audit")

        # Created directly, rather than relying on the audit signal handlers -
        # these tests are about access to entries, not about recording them.
        cls.entry = AuditLogEntry.objects.create(
            content_type=ContentType.objects.get_for_model(Part),
            object_pk=str(cls.part.pk),
            object_id=cls.part.pk,
            object_repr=str(cls.part),
            action=AuditLogEntry.Action.UPDATE,
            changes={"description": ["old", "MCP audit"]},
            actor=cls.user,
        )

        # Holds the same role as cls.user, but is not staff
        cls.non_staff_user = get_user_model().objects.create_user(
            username="audit_non_staff",
            password="password",
            email="audit-non-staff@example.org",
        )
        cls.non_staff_user.groups.add(cls.group)

        app, _ = Application.objects.get_or_create(
            name="mcp-audit-test-app",
            defaults={
                "client_type": "confidential",
                "authorization_grant_type": "client-credentials",
                "user": cls.user,
            },
        )
        expires = timezone.now() + datetime.timedelta(hours=1)

        def _token(user, token, scope):
            return AccessToken.objects.create(
                user=user, application=app, token=token, expires=expires, scope=scope
            )

        # 'g:read' as well as 'a:staff': newer cores serve the audit log via
        # IsAuthenticatedOrReadScope (and enforce its scope), older ones via
        # IsAdminOrAdminScope - carry both so the token suits either.
        cls.staff_token_staff = _token(
            cls.user, "mcp-audit-staff-staff", "a:staff g:read"
        )
        cls.non_staff_token_read = _token(
            cls.non_staff_user, "mcp-audit-nonstaff-read", "g:read"
        )
        cls.non_staff_token_staff = _token(
            cls.non_staff_user, "mcp-audit-nonstaff-staff", "a:staff g:read"
        )

    def _as(self, user, oauth2_token=None):
        context.set_current_user(user, oauth2_token=oauth2_token)
        self.addCleanup(context.set_current_user, None)

    async def _visible(self):
        return await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )

    async def test_staff_user_can_list_and_get_entries(self):
        self._as(self.user)

        listed = await list_audit_log(model_type="part.part", model_id=self.part.pk)
        self.assertIn(self.entry.pk, [e["pk"] for e in listed["results"]])

        detail = await get_audit_log_entry(
            self.entry.pk, filters={"changes_detail": True}
        )
        self.assertEqual(detail["pk"], self.entry.pk)
        self.assertEqual(detail["model_type"], "part.part")
        self.assertIn("changes_detail", detail)

    async def test_non_staff_user_is_rejected(self):
        """Holding the audited model's role is not enough without staff status."""
        self._as(self.non_staff_user)

        with self.assertRaises(ToolError) as cm:
            await list_audit_log()
        self.assertIn("staff", str(cm.exception).lower())

        with self.assertRaises(ToolError):
            await get_audit_log_entry(self.entry.pk)

    async def test_staff_user_without_audited_model_role_sees_no_entries(self):
        """Entries are still filtered by the caller's view permission on each audited model."""
        staff_no_role = await sync_to_async(get_user_model().objects.create_user)(
            username="audit_staff_no_role",
            password="password",
            email="audit-staff-no-role@example.org",
            is_staff=True,
        )
        self._as(staff_no_role)

        listed = await list_audit_log(model_type="part.part")
        self.assertEqual(listed["results"], [])

        with self.assertRaises(ToolError):
            await get_audit_log_entry(self.entry.pk)

    async def test_oauth2_bridge_honours_view_declared_staff_scope(self):
        """A non-staff user's 'g:read' token must not pass a staff-scoped view
        on an unmapped model - the scope derived for it must be 'a:staff',
        not the generic 'g:read' fallback (regression test for
        oauth2_bridge._required_alternate_scopes()).

        Uses a subclass pinned to IsAdminOrAdminScope, rather than the core
        view itself, so this doesn't depend on which permission class a
        given core version gives the audit log endpoint.
        """
        from audit.api import AuditLogViewSet
        from InvenTree.permissions import IsAdminOrAdminScope

        class StaffOnlyAuditLogViewSet(AuditLogViewSet):
            permission_classes: ClassVar[list] = [IsAdminOrAdminScope]

        self._as(self.non_staff_user, oauth2_token=self.non_staff_token_read)

        with self.assertRaises(ToolError):
            await call_view(StaffOnlyAuditLogViewSet, "GET", "/api/audit/")

    async def test_oauth2_rejected_by_proxied_view_without_scope_check(self):
        """call_view()'s pre-resolved OAuth2 authenticator must keep core's
        guard that refuses OAuth2 tokens on views whose permission classes
        don't enforce token scopes - otherwise any scoped token would pass
        a plain IsAuthenticated view when proxied through MCP.
        """
        from audit.api import AuditLogViewSet
        from rest_framework.permissions import IsAuthenticated
        from users.authentication import ExtendedOAuth2Authentication

        if not hasattr(ExtendedOAuth2Authentication, "view_enforces_scopes"):
            self.skipTest("core does not reject OAuth2 on unscoped views")

        class UnscopedAuditLogViewSet(AuditLogViewSet):
            permission_classes: ClassVar[list] = [IsAuthenticated]

        self._as(self.user, oauth2_token=self.staff_token_staff)

        with self.assertRaises(ToolError) as cm:
            await call_view(UnscopedAuditLogViewSet, "GET", "/api/audit/")
        self.assertIn("OAuth2", str(cm.exception))

    async def test_oauth2_token_with_staff_scope_succeeds(self):
        self._as(self.user, oauth2_token=self.staff_token_staff)

        listed = await list_audit_log(model_type="part.part")
        self.assertIn(self.entry.pk, [e["pk"] for e in listed["results"]])

        self.assertIn("list_audit_log", await self._visible())

    async def test_oauth2_staff_scope_does_not_bypass_staff_requirement(self):
        """IsAdminOrAdminScope alone would admit any 'a:staff' token - the tool must not."""
        self._as(self.non_staff_user, oauth2_token=self.non_staff_token_staff)

        with self.assertRaises(ToolError):
            await list_audit_log()

        self.assertNotIn("list_audit_log", await self._visible())

    async def test_visible_to_staff_only(self):
        self._as(self.user)
        names = await self._visible()
        self.assertIn("list_audit_log", names)
        self.assertIn("get_audit_log_entry", names)

        self._as(self.non_staff_user)
        names = await self._visible()
        self.assertNotIn("list_audit_log", names)
        self.assertNotIn("get_audit_log_entry", names)

    def test_describe_filters_covers_audit_log(self):
        result = describe_filters("audit_log")

        self.assertIn("part.part", result["filters"]["model_type"]["choices"])
        self.assertIn("timestamp", result["ordering_fields"])

    async def test_output_schema_derived_from_serializer(self):
        tools = {tool.name: tool for tool in await mcp.list_tools()}

        props = tools["get_audit_log_entry"].output_schema["properties"]
        self.assertIn("changes", props)
        self.assertIn("model_type", props)


@override_settings(PLUGIN_TESTING_SETUP=True)
class AuditLogVersionCompatTest(InvenTreeTestCase):
    """The audit log tools must degrade cleanly on InvenTree < 1.7.0 (no 'audit' app).

    Simulated by making the 'audit' modules unimportable, rather than actually
    downgrading InvenTree - so this also runs (and passes) on older cores.
    """

    def _without_audit_app(self):
        modules = {name: None for name in ("audit", "audit.api", "audit.serializers")}
        patcher = patch.dict(sys.modules, modules)
        patcher.start()
        self.addCleanup(patcher.stop)

        before = set(view_resolution._unresolved)
        self.addCleanup(view_resolution._unresolved.clear)
        self.addCleanup(view_resolution._unresolved.update, before)
        view_resolution._unresolved.discard(("audit.api", "AuditLogViewSet"))

    async def test_tools_report_unavailable(self):
        self._without_audit_app()
        context.set_current_user(self.user)
        self.addCleanup(context.set_current_user, None)

        with self.assertRaises(ToolError) as cm:
            await list_audit_log()
        self.assertIn("unavailable", str(cm.exception).lower())

        names = await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )
        self.assertNotIn("list_audit_log", names)
        self.assertNotIn("get_audit_log_entry", names)

    def test_describe_filters_reports_unavailable(self):
        self._without_audit_app()

        with self.assertRaises(ToolError):
            describe_filters("audit_log")

    def test_output_schemas_fall_back(self):
        from .output_schemas import _optional_schemas

        self._without_audit_app()

        self.assertEqual(
            _optional_schemas(
                "audit.serializers",
                "AuditLogEntrySerializer",
                "list_audit_log",
                "get_audit_log_entry",
            ),
            {
                "list_audit_log": {"type": "object"},
                "get_audit_log_entry": {"type": "object"},
            },
        )


class StockTrackingCompatTest(InvenTreeTestCase):
    """The stock tracking tools must degrade cleanly once core removes StockItemTracking.

    Newer InvenTree core versions removed the model along with its serializer
    and API views - the plugin must still load, and the tools must report as
    unavailable rather than crash.
    """

    def test_output_schemas_fall_back_for_missing_serializer(self):
        """A module that exists but lacks the class (AttributeError, not ImportError)."""
        from .output_schemas import _optional_schemas

        with patch.dict(sys.modules["stock.serializers"].__dict__):
            sys.modules["stock.serializers"].__dict__.pop(
                "StockTrackingSerializer", None
            )

            self.assertEqual(
                _optional_schemas(
                    "stock.serializers",
                    "StockTrackingSerializer",
                    "list_stock_tracking",
                    "get_stock_tracking",
                ),
                {
                    "list_stock_tracking": {"type": "object"},
                    "get_stock_tracking": {"type": "object"},
                },
            )

    @unittest.skipIf(StockItemTracking is not None, "StockItemTracking still in core")
    async def test_tools_report_unavailable(self):
        context.set_current_user(self.user)
        self.addCleanup(context.set_current_user, None)

        with self.assertRaises(ToolError) as cm:
            await list_stock_tracking()
        self.assertIn("unavailable", str(cm.exception).lower())

        with self.assertRaises(ToolError):
            await get_stock_tracking(1)

        names = await tool_visibility.visible_tool_names(
            tool.name for tool in await mcp.list_tools()
        )
        self.assertNotIn("list_stock_tracking", names)
        self.assertNotIn("get_stock_tracking", names)
