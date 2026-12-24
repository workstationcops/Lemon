"""Sprint Order Fixes & Product Codes acceptance tests.

Covers:
- S1 migration v9 tables, backfill, reset/backup/restore/sample books inclusion
- S2 stable credit note numbers and dates
- S3 credit notes filed in the month of their own date
- S4 order fixes (state, GSTIN, export choice, zero GST, refund item, clear)
- S5 recalculation without a new upload
- S6 product list and product code saving with recalculation
- S7 protect old summary-only months from silent replacement
- S8 private database file permissions
"""

from __future__ import annotations

import os
import sqlite3
import stat
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.migrations import LATEST_SCHEMA_VERSION, MIGRATIONS, get_schema_version
from src.db.store import WorkspaceStore
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.ingest.shiprocket_csv import read_shiprocket_shipments
from src.ingest.shopify_csv import read_shopify_orders
from src.schema import (
    CompanyCreateRequest,
    CreditNote,
    EntityType,
    SafeEndState,
    SalesReconSummary,
    SKUHsnOverrideRecord,
    SKUHsnOverrideUpsertRequest,
    TaxSupplyType,
)
from tests.ship_builders import (
    payment,
    razorpay_csv,
    shipment,
    shiprocket_csv,
    shopify_csv,
    shopify_order,
)

SELLER_GSTIN = "27AABCL1234C1Z4"
VALID_BUYER_GSTIN = "27AABCP3322K1ZI"
INVALID_BUYER_GSTIN = "27AABCL1234C1Z5"


def _rows(*orders: list[dict[str, str]]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for order in orders:
        rows.extend(order)
    return rows


class _BaseCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.store = WorkspaceStore(self.tmp_path / "fix_store.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.headers = {"X-Lemon-CSRF": token}

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def _set_profile(
        self,
        *,
        turnover: str = "15000000.00",
        gstin: str = SELLER_GSTIN,
        state: str = "MH",
    ):
        resp = self.client.post(
            "/api/v1/workspace/profile",
            json={
                "brand_name": "Lemon Test Brand",
                "brand_gstin": gstin,
                "brand_state": state,
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": turnover,
            },
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp

    def _save_sales(
        self,
        shopify_rows: list[dict[str, str]],
        ship_rows: list[dict[str, str]] | None = None,
        rzp_rows: list[dict[str, str]] | None = None,
        *,
        recon_date: str = "2026-12-31",
        return_period: str | None = None,
        company_id: str | None = None,
        replace_old_months: bool | None = None,
        seller_state: str = "MH",
    ):
        payload: dict[str, object] = {
            "seller_state": seller_state,
            "shopify_csv": shopify_csv(shopify_rows),
            "shiprocket_csv": shiprocket_csv(ship_rows) if ship_rows else "",
            "razorpay_csv": razorpay_csv(rzp_rows) if rzp_rows else "",
            "recon_date": recon_date,
        }
        if return_period is not None:
            payload["return_period"] = return_period
        if company_id is not None:
            payload["company_id"] = company_id
        if replace_old_months is not None:
            payload["replace_old_months"] = replace_old_months
        return self.client.post(
            "/api/v1/workspace/sales/save", json=payload, headers=self.headers
        )

    def _simple_bundle(
        self,
        name: str = "#1001",
        day: str = "2026-12-05",
        total: str = "1050.00",
        taxes: str = "50.00",
        **order_extra: str,
    ) -> tuple[list[dict[str, str]], list[dict[str, str]], list[dict[str, str]]]:
        rows = shopify_order(
            name, day, total, taxes, **order_extra
        )
        ships = [shipment(name, total, shipped=day)]
        rzps = [payment(name, total)]
        return rows, ships, rzps

    def _save_order_fixes(self, fixes: list[dict[str, object]], **extra):
        payload: dict[str, object] = {"fixes": fixes}
        payload.update(extra)
        return self.client.post(
            "/api/v1/workspace/sales/order-fixes", json=payload, headers=self.headers
        )

    def _code(self, summary_body: dict, code: str) -> bool:
        return any(ex.get("code") == code for ex in summary_body.get("exceptions", []))


class TestOrderFixes(_BaseCase):
    def _upload_missing_state(self):
        rows = shopify_order("#1001", "2026-12-05", "1050.00", "50.00", state="")
        ships = [shipment("#1001", "1050.00")]
        rzps = [payment("#1001", "1050.00")]
        resp = self._save_sales(rows, ships, rzps)
        self.assertEqual(resp.status_code, 422, resp.text)
        self.assertTrue(self._code(resp.json()["summary"], "MISSING_BUYER_STATE"))
        return rows, ships, rzps

    def test_01_state_fix_recalculates_and_removes_missing_state(self) -> None:
        self._upload_missing_state()
        fixed = self._save_order_fixes(
            [{"order_id": "#1001", "buyer_state": "Karnataka"}]
        )
        self.assertEqual(fixed.status_code, 200, fixed.text)
        body = fixed.json()
        self.assertEqual(body["status"], "saved")
        self.assertEqual(body["saved_count"], 1)
        self.assertEqual(body["affected_periods"], ["122026"])
        summary = body["summaries_by_period"]["122026"]
        self.assertFalse(self._code(summary, "MISSING_BUYER_STATE"))
        lines = summary["outward_lines"]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["place_of_supply"], "29")
        self.assertEqual(lines[0]["supply_kind"], "b2c")

        listed = self.client.get(
            "/api/v1/workspace/sales/order-fixes", headers=self.headers
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        fixes = listed.json()["fixes"]
        self.assertEqual(len(fixes), 1)
        self.assertEqual(fixes[0]["order_id"], "#1001")
        self.assertEqual(fixes[0]["buyer_state"], "KA")

    def test_02_reupload_keeps_fix(self) -> None:
        rows, ships, rzps = self._upload_missing_state()
        fixed = self._save_order_fixes(
            [{"order_id": "#1001", "buyer_state": "Karnataka"}]
        )
        self.assertEqual(fixed.status_code, 200, fixed.text)
        again = self._save_sales(rows, ships, rzps)
        self.assertEqual(again.status_code, 200, again.text)
        summary = again.json()["summary"]
        self.assertFalse(self._code(summary, "MISSING_BUYER_STATE"))
        self.assertEqual(summary["outward_lines"][0]["place_of_supply"], "29")

    def test_03_mistyped_gstin_cleared_to_b2c_no_prepare_exception(self) -> None:
        self._set_profile()
        rows = shopify_order(
            "#1002",
            "2026-12-05",
            "1050.00",
            "50.00",
            Notes=f"GSTIN: {INVALID_BUYER_GSTIN}",
        )
        ships = [shipment("#1002", "1050.00")]
        rzps = [payment("#1002", "1050.00")]
        saved = self._save_sales(rows, ships, rzps)
        self.assertEqual(saved.status_code, 200, saved.text)
        # Prepare before the fix flags the invalid customer GSTIN.
        prep_before = self.client.post(
            "/api/v1/filing/prepare/122026",
            json={"as_of_date": "2027-01-05"},
            headers=self.headers,
        )
        before_codes = {e["code"] for e in prep_before.json().get("exceptions", [])}
        self.assertIn("INVALID_BUYER_GSTIN_TREATED_B2CS", before_codes)

        fixed = self._save_order_fixes([{"order_id": "#1002", "no_buyer_gstin": True}])
        self.assertEqual(fixed.status_code, 200, fixed.text)
        summary = fixed.json()["summaries_by_period"]["122026"]
        self.assertEqual(summary["outward_lines"][0]["recipient_gstin"], "")
        self.assertEqual(summary["outward_lines"][0]["supply_kind"], "b2c")
        prep_after = self.client.post(
            "/api/v1/filing/prepare/122026",
            json={"as_of_date": "2027-01-05"},
            headers=self.headers,
        )
        after_codes = {e["code"] for e in prep_after.json().get("exceptions", [])}
        self.assertNotIn("INVALID_BUYER_GSTIN_TREATED_B2CS", after_codes)

    def test_04_valid_gstin_fix_becomes_b2b_with_number(self) -> None:
        self._set_profile()
        rows, ships, rzps = self._simple_bundle("#1003")
        saved = self._save_sales(rows, ships, rzps)
        self.assertEqual(saved.status_code, 200, saved.text)
        fixed = self._save_order_fixes(
            [{"order_id": "#1003", "buyer_gstin": VALID_BUYER_GSTIN}]
        )
        self.assertEqual(fixed.status_code, 200, fixed.text)
        summary = fixed.json()["summaries_by_period"]["122026"]
        line = summary["outward_lines"][0]
        self.assertEqual(line["supply_kind"], "b2b")
        self.assertEqual(line["recipient_gstin"], VALID_BUYER_GSTIN)

    def test_05_one_bad_fix_rejects_whole_request_and_names_order(self) -> None:
        rows, ships, rzps = self._simple_bundle("#1004")
        saved = self._save_sales(rows, ships, rzps)
        self.assertEqual(saved.status_code, 200, saved.text)
        for bad_fix in (
            {"order_id": "#1004", "buyer_state": "Atlantis"},
            {"order_id": "#1004", "buyer_gstin": "27AABCL1234C1Z9"},
            {"order_id": "#9999", "buyer_state": "KA"},
        ):
            resp = self._save_order_fixes(
                [{"order_id": "#1004", "buyer_state": "KA"}, bad_fix]
            )
            self.assertEqual(resp.status_code, 422, resp.text)
            error = resp.json().get("error", "")
            self.assertIn(str(bad_fix["order_id"]), error)
            self.assertTrue(error)
            listed = self.client.get(
                "/api/v1/workspace/sales/order-fixes", headers=self.headers
            ).json()
            self.assertEqual(listed.get("fixes", []), [])

    def test_06_wildcard_export_choice_applies_to_existing_and_later_us_orders(self) -> None:
        us_rows = _rows(
            shopify_order("#2001", "2026-12-05", "1050.00", "0.00", state="", country="US"),
            shopify_order("#2002", "2026-12-06", "1180.00", "0.00", state="", country="US"),
        )
        us_ships = [
            shipment("#2001", "1050.00"),
            shipment("#2002", "1180.00"),
        ]
        us_rzps = [payment("#2001", "1050.00"), payment("#2002", "1180.00")]
        saved = self._save_sales(us_rows, us_ships, us_rzps)
        self.assertEqual(saved.status_code, 422, saved.text)
        self.assertTrue(self._code(saved.json()["summary"], "EXPORT_ORDER_NEEDS_CHOICE"))

        fixed = self._save_order_fixes(
            [{"order_id": "*", "export_choice": "without_tax"}]
        )
        self.assertEqual(fixed.status_code, 200, fixed.text)
        body = fixed.json()
        self.assertEqual(body["affected_periods"], ["122026"])
        summary = body["summaries_by_period"]["122026"]
        self.assertFalse(self._code(summary, "EXPORT_ORDER_NEEDS_CHOICE"))
        self.assertEqual(len(summary["outward_lines"]), 2)
        self.assertTrue(all(l["supply_kind"] == "exp_wop" for l in summary["outward_lines"]))

        # A US order uploaded next month also receives the wildcard choice.
        jan_rows = shopify_order("#2003", "2027-01-06", "1050.00", "0.00", state="", country="US")
        jan_ships = [shipment("#2003", "1050.00", shipped="2027-01-06")]
        jan_rzps = [payment("#2003", "1050.00", settled_at="2027-01-08")]
        jan_saved = self._save_sales(
            jan_rows, jan_ships, jan_rzps, recon_date="2027-01-31"
        )
        self.assertEqual(jan_saved.status_code, 200, jan_saved.text)
        jan_summary = jan_saved.json()["summary"]
        self.assertFalse(self._code(jan_summary, "EXPORT_ORDER_NEEDS_CHOICE"))
        self.assertEqual(jan_summary["outward_lines"][0]["supply_kind"], "exp_wop")

        # Wildcard cannot carry any other field.
        bad = self._save_order_fixes(
            [{"order_id": "*", "export_choice": "without_tax", "buyer_state": "KA"}]
        )
        self.assertEqual(bad.status_code, 422, bad.text)

    def test_07_zero_gst_confirmed_and_08_clear(self) -> None:
        rows = shopify_order(
            "#3001",
            "2026-12-05",
            "500.00",
            "0.00",
            lines=[("Mystery Gift", "500.00", "MYST-1", 1)],
        )
        ships = [shipment("#3001", "500.00")]
        rzps = [payment("#3001", "500.00")]
        saved = self._save_sales(rows, ships, rzps)
        self.assertEqual(saved.status_code, 422, saved.text)
        self.assertTrue(self._code(saved.json()["summary"], "ZERO_TAX_ON_TAXABLE_GOODS"))

        fixed = self._save_order_fixes(
            [{"order_id": "#3001", "zero_gst_confirmed": True}]
        )
        self.assertEqual(fixed.status_code, 200, fixed.text)
        summary = fixed.json()["summaries_by_period"]["122026"]
        self.assertFalse(self._code(summary, "ZERO_TAX_ON_TAXABLE_GOODS"))
        self.assertEqual(summary["outward_lines"][0]["supply_kind"], "nil_rated")

        cleared = self._save_order_fixes([{"order_id": "#3001", "clear": True}])
        self.assertEqual(cleared.status_code, 200, cleared.text)
        self.assertTrue(
            self._code(cleared.json()["summaries_by_period"]["122026"], "ZERO_TAX_ON_TAXABLE_GOODS")
        )
        listed = self.client.get(
            "/api/v1/workspace/sales/order-fixes", headers=self.headers
        ).json()
        self.assertEqual(listed["fixes"], [])

    def test_fix_for_one_field_keeps_other_fields(self) -> None:
        rows = shopify_order("#1005", "2026-12-05", "1050.00", "50.00", state="")
        ships = [shipment("#1005", "1050.00")]
        rzps = [payment("#1005", "1050.00")]
        self._save_sales(rows, ships, rzps)
        first = self._save_order_fixes([{"order_id": "#1005", "buyer_state": "KA"}])
        self.assertEqual(first.status_code, 200, first.text)
        second = self._save_order_fixes(
            [{"order_id": "#1005", "buyer_gstin": VALID_BUYER_GSTIN}]
        )
        self.assertEqual(second.status_code, 200, second.text)
        summary = second.json()["summaries_by_period"]["122026"]
        line = summary["outward_lines"][0]
        self.assertEqual(line["place_of_supply"], "29")
        self.assertEqual(line["supply_kind"], "b2b")
        self.assertEqual(line["recipient_gstin"], VALID_BUYER_GSTIN)

    def test_18a_refund_item_tee_and_wildcard_and_too_large(self) -> None:
        for sku, hsn in (("TEE-1", "610910"), ("SER-1", "330300")):
            self.store.upsert_sku_hsn_override(
                SKUHsnOverrideUpsertRequest(sku=sku, hsn_code=hsn)
            )
        rows = shopify_order(
            "#4001",
            "2026-12-05",
            "2230.00",
            "230.00",
            status="partially_refunded",
            Refunded_Amount="1050.00",
            lines=[
                ("Cotton Tee", "1050.00", "TEE-1", 1),
                ("Serum", "1180.00", "SER-1", 1),
            ],
        )
        ships = [shipment("#4001", "2230.00")]
        saved = self._save_sales(rows, ships, [])
        # Payment missing is a warning; allow 200/422 but ensure summary saved.
        self.assertIn(saved.status_code, (200, 422), saved.text)
        fixed = self._save_order_fixes(
            [{"order_id": "#4001", "refund_item": "TEE-1"}]
        )
        self.assertEqual(fixed.status_code, 200, fixed.text)
        summary = fixed.json()["summaries_by_period"]["122026"]
        self.assertFalse(self._code(summary, "MIXED_RATE_REFUND_SPLIT"))
        cn = summary["credit_notes"][0]
        self.assertEqual(len(cn["tax_lines"]), 1)
        line = cn["tax_lines"][0]
        self.assertEqual(Decimal(str(line["gst_rate_pct"])), Decimal("5.00"))
        self.assertEqual(Decimal(str(line["taxable_value"])), Decimal("1000.00"))
        self.assertEqual(Decimal(str(line["cgst"])), Decimal("25.00"))
        self.assertEqual(Decimal(str(line["sgst"])), Decimal("25.00"))
        self.assertEqual(Decimal(str(cn["total_value"])), Decimal("1050.00"))

        # Wildcard shares the refund across lines without the mixed-rate exception.
        star = self._save_order_fixes([{"order_id": "#4001", "refund_item": "*"}])
        self.assertEqual(star.status_code, 200, star.text)
        star_summary = star.json()["summaries_by_period"]["122026"]
        self.assertFalse(self._code(star_summary, "MIXED_RATE_REFUND_SPLIT"))
        star_cn = star_summary["credit_notes"][0]
        self.assertEqual(len(star_cn["tax_lines"]), 2)
        self.assertEqual(
            sorted(Decimal(str(tl["gst_rate_pct"])) for tl in star_cn["tax_lines"]),
            [Decimal("5.00"), Decimal("18.00")],
        )

        # Refund above the tee's value with tax (Rs 1,115 > Rs 1,050) is refused.
        over_rows = shopify_order(
            "#4002",
            "2026-12-05",
            "2230.00",
            "230.00",
            status="partially_refunded",
            Refunded_Amount="1115.00",
            lines=[
                ("Cotton Tee", "1050.00", "TEE-1", 1),
                ("Serum", "1180.00", "SER-1", 1),
            ],
        )
        over_ships = [shipment("#4002", "2230.00")]
        saved_over = self._save_sales(over_rows, over_ships, [])
        self.assertIn(saved_over.status_code, (200, 422), saved_over.text)
        bad = self._save_order_fixes([{"order_id": "#4002", "refund_item": "TEE-1"}])
        self.assertEqual(bad.status_code, 422, bad.text)
        self.assertIn("#4002", bad.json()["error"])
        missing_key = self._save_order_fixes(
            [{"order_id": "#4002", "refund_item": "NO-SUCH-KEY"}]
        )
        self.assertEqual(missing_key.status_code, 422, missing_key.text)

    def test_20_orders_list_shows_uploaded_facts_and_fix(self) -> None:
        rows = _rows(
            shopify_order("#1005", "2026-12-05", "1050.00", "50.00", state="", lines=[("Cotton Tee", "1050.00", "TEE-1", 2)]),
            shopify_order("#1009", "2026-12-06", "1180.00", "180.00", state="", lines=[("Cap", "1180.00", "CAP-1", 1)]),
        )
        ships = [shipment("#1005", "1050.00"), shipment("#1009", "1180.00")]
        rzps = [payment("#1005", "1050.00"), payment("#1009", "1180.00")]
        saved = self._save_sales(rows, ships, rzps)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        fixed = self._save_order_fixes([{"order_id": "#1005", "buyer_state": "KA"}])
        self.assertEqual(fixed.status_code, 200, fixed.text)

        resp = self.client.get(
            "/api/v1/workspace/sales/orders",
            params={"return_period": "122026", "order_ids": "#1005,#1009,#9999"},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        orders = resp.json()["orders"]
        self.assertEqual([o["order_id"] for o in orders], ["#1005", "#1009"])
        first, second = orders
        self.assertEqual(first["order_date"], "2026-12-05")
        self.assertTrue(first["customer"])
        self.assertEqual(Decimal(str(first["total"])), Decimal("1050.00"))
        self.assertEqual(first["buyer_state"], "")
        self.assertIsNotNone(first["fix"])
        self.assertEqual(first["fix"]["buyer_state"], "KA")
        self.assertIsNone(second["fix"])
        self.assertEqual(first["items"], "Cotton Tee x2")
        self.assertGreaterEqual(len(first["item_options"]), 1)
        self.assertEqual(first["item_options"][0]["product_key"], "TEE-1")

        # Without ids: only orders with a saved fix are shown.
        with_fix = self.client.get(
            "/api/v1/workspace/sales/orders",
            params={"return_period": "122026"},
            headers=self.headers,
        )
        self.assertEqual(with_fix.status_code, 200, with_fix.text)
        self.assertEqual([o["order_id"] for o in with_fix.json()["orders"]], ["#1005"])

        too_many = ",".join(f"#{i}" for i in range(201))
        over = self.client.get(
            "/api/v1/workspace/sales/orders",
            params={"order_ids": too_many},
            headers=self.headers,
        )
        self.assertEqual(over.status_code, 422, over.text)


class TestProductCodes(_BaseCase):
    def _product_order(self, name: str, day: str, sku: str, title: str, price: str = "1050.00", taxes: str = "50.00"):
        rows = shopify_order(
            name,
            day,
            price,
            taxes,
            lines=[(title, price, sku, 1)],
        )
        return rows, [shipment(name, price, shipped=day)], [payment(name, price)]

    def test_12_saving_product_code_recalculates_month_and_clears_prepare_error(self) -> None:
        self._set_profile(turnover="65000000.00")
        rows, ships, rzps = self._product_order("#5001", "2026-12-05", "MYST-1", "Mystery Item")
        saved = self._save_sales(rows, ships, rzps)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        summary = saved.json()["summary"]
        self.assertEqual(summary["outward_lines"][0]["hsn_code"], "")

        listed = self.client.get(
            "/api/v1/workspace/sales/products",
            params={"return_period": "122026"},
            headers=self.headers,
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        products = listed.json()["products"]
        target = next(p for p in products if p["product_key"] == "MYST-1")
        self.assertTrue(target["needs_code"])
        self.assertEqual(target["min_digits"], 6)
        self.assertEqual(listed.json()["min_digits"], 6)

        posted = self.client.post(
            "/api/v1/workspace/sales/products",
            json={
                "items": [
                    {
                        "product_key": "MYST-1",
                        "sku": "MYST-1",
                        "title": "Mystery Item",
                        "hsn_code": "610910",
                    }
                ]
            },
            headers=self.headers,
        )
        self.assertEqual(posted.status_code, 200, posted.text)
        body = posted.json()
        self.assertEqual(body["saved_count"], 1)
        self.assertEqual(body["affected_periods"], ["122026"])
        latest = self.store.get_latest_sales_summary(return_period="122026")
        self.assertIsNotNone(latest)
        assert latest is not None
        self.assertEqual(latest[0].outward_lines[0].hsn_code, "610910")

        prep = self.client.post(
            "/api/v1/filing/prepare/122026",
            json={"as_of_date": "2027-01-05"},
            headers=self.headers,
        )
        codes = {e["code"] for e in prep.json().get("exceptions", [])}
        self.assertNotIn("TABLE12_OUTWARD_HSN_INVALID", codes)

    def test_13_product_without_sku_coded_by_name(self) -> None:
        rows, ships, rzps = self._product_order("#5002", "2026-12-05", "", "Cotton Tee")
        saved = self._save_sales(rows, ships, rzps)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        listed = self.client.get(
            "/api/v1/workspace/sales/products",
            params={"return_period": "122026"},
            headers=self.headers,
        ).json()
        product = next(p for p in listed["products"] if p["product_key"] == "COTTON TEE")
        self.assertEqual(product["sku"], "")
        posted = self.client.post(
            "/api/v1/workspace/sales/products",
            json={
                "items": [
                    {
                        "product_key": "COTTON TEE",
                        "sku": "",
                        "title": "Cotton Tee",
                        "hsn_code": "610910",
                        "gst_rate_pct": "5",
                    }
                ]
            },
            headers=self.headers,
        )
        self.assertEqual(posted.status_code, 200, posted.text)
        latest = self.store.get_latest_sales_summary(return_period="122026")
        assert latest is not None
        self.assertEqual(latest[0].outward_lines[0].hsn_code, "610910")

    def test_14_products_list_counts_values_needs_code_and_biggest_first(self) -> None:
        self._set_profile(turnover="15000000.00")
        rows = _rows(
            shopify_order(
                "#5101",
                "2026-12-05",
                "2230.00",
                "230.00",
                lines=[
                    ("Perfume", "1180.00", "PRF-1", 1),
                    ("Mystery Box", "1050.00", "BOX-1", 1),
                ],
            ),
            shopify_order(
                "#5102",
                "2026-12-06",
                "1050.00",
                "50.00",
                lines=[("Mystery Box", "1050.00", "BOX-1", 1)],
            ),
        )
        ships = [shipment("#5101", "2230.00"), shipment("#5102", "1050.00")]
        rzps = [payment("#5101", "2230.00"), payment("#5102", "1050.00")]
        saved = self._save_sales(rows, ships, rzps)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        self.store.upsert_sku_hsn_override(
            SKUHsnOverrideUpsertRequest(sku="PRF-1", hsn_code="330300")
        )
        listed = self.client.get(
            "/api/v1/workspace/sales/products", headers=self.headers
        )
        self.assertEqual(listed.status_code, 200, listed.text)
        body = listed.json()
        self.assertEqual(body["min_digits"], 4)
        products = body["products"]
        self.assertEqual(products[0]["product_key"], "BOX-1")
        self.assertEqual(products[0]["orders_count"], 2)
        self.assertEqual(Decimal(str(products[0]["sales_value"])), Decimal("2100.00"))
        self.assertEqual(products[1]["product_key"], "PRF-1")
        self.assertEqual(products[1]["hsn_source"], "founder")
        self.assertEqual(products[1]["hsn_code"], "330300")
        self.assertEqual(Decimal(str(products[1]["gst_rate_pct"])), Decimal("18.00"))
        self.assertEqual(body["needs_code_count"], 1)
        self.assertTrue(products[0]["needs_code"])
        self.assertFalse(products[1]["needs_code"])

    def test_15_products_post_one_bad_code_saves_nothing(self) -> None:
        before = self.store.list_sku_hsn_overrides()
        resp = self.client.post(
            "/api/v1/workspace/sales/products",
            json={
                "items": [
                    {"product_key": "GOOD-1", "hsn_code": "610910"},
                    {"product_key": "BAD-1", "hsn_code": "12345"},
                ]
            },
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 422, resp.text)
        self.assertEqual(self.store.list_sku_hsn_overrides(), before)
        bad_rate = self.client.post(
            "/api/v1/workspace/sales/products",
            json={
                "items": [
                    {"product_key": "GOOD-1", "hsn_code": "610910", "gst_rate_pct": "7"}
                ]
            },
            headers=self.headers,
        )
        self.assertEqual(bad_rate.status_code, 422, bad_rate.text)
        self.assertEqual(self.store.list_sku_hsn_overrides(), before)

    def test_existing_override_post_and_delete_recalculate_and_return_affected_periods(self) -> None:
        rows, ships, rzps = self._product_order("#5201", "2026-12-05", "TEE-9", "Cotton Tee")
        saved = self._save_sales(rows, ships, rzps)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        posted = self.client.post(
            "/api/v1/hsn/overrides",
            json={"sku": "TEE-9", "hsn_code": "610910"},
            headers=self.headers,
        )
        self.assertEqual(posted.status_code, 200, posted.text)
        self.assertEqual(posted.json()["affected_periods"], ["122026"])
        latest = self.store.get_latest_sales_summary(return_period="122026")
        assert latest is not None
        self.assertEqual(latest[0].outward_lines[0].hsn_code, "610910")

        deleted = self.client.delete(
            "/api/v1/hsn/overrides/TEE-9", headers=self.headers
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertEqual(deleted.json()["affected_periods"], ["122026"])
        latest_after = self.store.get_latest_sales_summary(return_period="122026")
        assert latest_after is not None
        self.assertEqual(latest_after[0].outward_lines[0].hsn_code, "")


class TestCreditNotesAndMonths(_BaseCase):
    def _two_rto_orders(self):
        rows = _rows(
            shopify_order("#6001", "2026-12-05", "1050.00", "50.00"),
            shopify_order("#6002", "2026-12-06", "1050.00", "50.00"),
        )
        ships = [
            shipment(
                "#6001",
                "1050.00",
                status="RTO Delivered",
                RTO_Delivered_Date="2026-12-12",
            ),
            shipment(
                "#6002",
                "1050.00",
                status="RTO Delivered",
                RTO_Delivered_Date="2026-12-13",
            ),
        ]
        rzps = [payment("#6001", "1050.00"), payment("#6002", "1050.00")]
        return rows, ships, rzps

    def test_09_credit_note_numbers_never_change_on_reupload(self) -> None:
        rows, ships, rzps = self._two_rto_orders()
        numbers: list[list[str]] = []
        for _ in range(3):
            resp = self._save_sales(rows, ships, rzps)
            self.assertIn(resp.status_code, (200, 422), resp.text)
            numbers.append(
                [cn["credit_note_no"] for cn in resp.json()["summary"]["credit_notes"]]
            )
        self.assertEqual(len(numbers[0]), 2)
        self.assertEqual(numbers[0], numbers[1])
        self.assertEqual(numbers[1], numbers[2])
        self.assertEqual(len(set(numbers[0])), 2)

    def test_11_estimated_date_keeps_number_and_real_date_replaces(self) -> None:
        rows = shopify_order("#6101", "2026-12-05", "1050.00", "50.00")
        estimated_ship = [shipment("#6101", "1050.00", status="RTO Delivered")]
        first = self._save_sales(rows, estimated_ship, [payment("#6101", "1050.00")])
        self.assertIn(first.status_code, (200, 422), first.text)
        cn_first = first.json()["summary"]["credit_notes"][0]
        self.assertTrue(cn_first["date_is_estimated"])
        self.assertEqual(cn_first["credit_note_date"], "2026-12-31")

        real_ship = [
            shipment(
                "#6101",
                "1050.00",
                status="RTO Delivered",
                RTO_Delivered_Date="2026-12-28",
            )
        ]
        second = self._save_sales(rows, real_ship, [payment("#6101", "1050.00")])
        self.assertIn(second.status_code, (200, 422), second.text)
        cn_second = second.json()["summary"]["credit_notes"][0]
        self.assertEqual(cn_second["credit_note_no"], cn_first["credit_note_no"])
        self.assertEqual(cn_second["credit_note_date"], "2026-12-28")
        self.assertFalse(cn_second["date_is_estimated"])

        # Uploading an estimated date again must not undo the real date.
        third = self._save_sales(rows, estimated_ship, [payment("#6101", "1050.00")])
        self.assertIn(third.status_code, (200, 422), third.text)
        cn_third = third.json()["summary"]["credit_notes"][0]
        self.assertEqual(cn_third["credit_note_no"], cn_first["credit_note_no"])
        self.assertEqual(cn_third["credit_note_date"], "2026-12-28")
        self.assertFalse(cn_third["date_is_estimated"])

    def test_10_january_return_is_in_january_return_not_december(self) -> None:
        self._set_profile()
        self.store.upsert_sku_hsn_override(
            SKUHsnOverrideUpsertRequest(sku="TEE-1", hsn_code="610910")
        )
        rows = shopify_order(
            "#6201",
            "2026-12-05",
            "1050.00",
            "50.00",
            Notes=f"GSTIN: {VALID_BUYER_GSTIN}",
        )
        ships = [
            shipment(
                "#6201",
                "1050.00",
                status="RTO Delivered",
                RTO_Delivered_Date="2027-01-09",
            )
        ]
        rzps = [payment("#6201", "1050.00")]
        saved = self._save_sales(rows, ships, rzps)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        cn = saved.json()["summary"]["credit_notes"][0]
        self.assertEqual(cn["credit_note_date"], "2027-01-09")

        dec_prep = self.client.post(
            "/api/v1/filing/prepare/122026",
            json={"as_of_date": "2027-01-10"},
            headers=self.headers,
        )
        self.assertIn(dec_prep.status_code, (200, 422), dec_prep.text)
        dec_body = dec_prep.json()
        dec_cdnr_docs = [
            str(note.get("nt_num", ""))
            for group in dec_body["gstr1_payload"].get("cdnr", [])
            for note in group.get("nt", [])
        ]
        self.assertNotIn(cn["credit_note_no"], dec_cdnr_docs)
        self.assertEqual(dec_body.get("credit_notes_count", 0), 0)

        jan_prep = self.client.post(
            "/api/v1/filing/prepare/012027",
            json={"as_of_date": "2027-02-05"},
            headers=self.headers,
        )
        self.assertIn(jan_prep.status_code, (200, 422), jan_prep.text)
        jan_body = jan_prep.json()
        jan_cdnr_docs = [
            str(note.get("nt_num", ""))
            for group in jan_body["gstr1_payload"].get("cdnr", [])
            for note in group.get("nt", [])
        ]
        self.assertIn(cn["credit_note_no"], jan_cdnr_docs)
        self.assertEqual(jan_body.get("credit_notes_count", 0), 1)
        # January's own sales file is still missing: say so, and name the refund.
        missing = [
            e
            for e in jan_body.get("exceptions", [])
            if e["code"] == "NO_SALES_UPLOADED_FOR_PERIOD"
        ]
        self.assertEqual(len(missing), 1)
        self.assertIn("1 refund of an earlier order is already in", missing[0]["narration"])

    def test_10b_order_that_cannot_be_read_stops_the_recalculation(self) -> None:
        self._set_profile()
        saved = self._save_sales(
            shopify_order("#6301", "2026-12-05", "1050.00", "50.00"), [], []
        )
        self.assertIn(saved.status_code, (200, 422), saved.text)
        with self.store._db._write_tx() as conn:
            conn.execute("UPDATE sales_orders SET order_json = '{}'")
        with self.assertRaises(ValueError):
            self.store.recalculate_sales_months(["122026"])

    def test_list_credit_notes_for_month_and_ca_register(self) -> None:
        rows = shopify_order("#6301", "2026-12-05", "1050.00", "50.00")
        ships = [
            shipment(
                "#6301",
                "1050.00",
                status="RTO Delivered",
                RTO_Delivered_Date="2027-01-09",
            )
        ]
        saved = self._save_sales(rows, ships, [payment("#6301", "1050.00")])
        self.assertIn(saved.status_code, (200, 422), saved.text)
        jan_notes, _ = self.store.list_credit_notes_for_month("012027")
        dec_notes, _ = self.store.list_credit_notes_for_month("122026")
        self.assertEqual(len(jan_notes), 1)
        self.assertEqual(dec_notes, [])

        from src.export.ca_audit_pack import export_sales_rto_cod_razorpay_register_csv

        summary, _, _ = self.store.get_latest_sales_summary(return_period="122026")
        csv_text = export_sales_rto_cod_razorpay_register_csv(
            summary,
            return_period="122026",
            period_credit_notes=dec_notes,
        )
        self.assertNotIn(jan_notes[0].credit_note_no, csv_text)
        jan_csv = export_sales_rto_cod_razorpay_register_csv(
            None,
            return_period="012027",
            period_credit_notes=jan_notes,
        )
        self.assertIn(jan_notes[0].credit_note_no, jan_csv)

    def test_17_migration_v8_backfills_credit_notes_and_new_upload_keeps_numbers(self) -> None:
        db = self.tmp_path / "v8_with_notes.db"
        summary = SalesReconSummary(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            total_orders=2,
            prepaid_orders=2,
            cod_orders=0,
            delivered_or_dispatched_orders=0,
            rto_orders=2,
            cancelled_or_unshipped_orders=0,
            credit_notes=(
                CreditNote(
                    credit_note_no="CN-2627-0007",
                    invoice_number="6001",
                    credit_note_date=date(2026, 12, 12),
                    original_order_id="#6001",
                    reason="RTO Delivered — Section 34 CGST Act Sales Return",
                    supply_type=TaxSupplyType.INTRA_STATE,
                    taxable_value=Decimal("1000.00"),
                    cgst=Decimal("25.00"),
                    sgst=Decimal("25.00"),
                    total_value=Decimal("1050.00"),
                ),
                CreditNote(
                    credit_note_no="CN-2627-0008",
                    invoice_number="6002",
                    credit_note_date=date(2026, 12, 13),
                    original_order_id="#6002",
                    reason="Partial Return / Refund — Section 34 CGST Act Credit Note",
                    supply_type=TaxSupplyType.INTRA_STATE,
                    taxable_value=Decimal("500.00"),
                    cgst=Decimal("12.50"),
                    sgst=Decimal("12.50"),
                    total_value=Decimal("525.00"),
                ),
            ),
        )
        conn = sqlite3.connect(str(db), isolation_level=None)
        try:
            for spec in MIGRATIONS[:8]:
                conn.execute("BEGIN IMMEDIATE")
                spec.apply(conn)
                conn.execute(f"PRAGMA user_version = {spec.version}")
                if spec.version >= 2:
                    conn.execute(
                        "INSERT OR REPLACE INTO schema_migrations "
                        "(version, name, applied_at, pre_migration_snapshot) "
                        "VALUES (?, ?, '2026-12-01T00:00:00+00:00', '')",
                        (spec.version, spec.name),
                    )
                conn.execute("COMMIT")
            conn.execute(
                "INSERT INTO sales_recon_runs (run_id, company_id, return_period, recon_date, "
                "seller_state, safe_end_state, net_gst_sales_total, cod_pending_total, "
                "bank_received_total, summary_json, created_at) "
                "VALUES ('SAL-V8', 'default', '122026', '2026-12-31', 'MH', "
                "'auto_verified', '0.00', '0.00', '0.00', ?, "
                "'2026-12-31T00:00:00+00:00')",
                (summary.model_dump_json(),),
            )
        finally:
            conn.close()
        self.assertEqual(get_schema_version(db), 8)

        store = WorkspaceStore(db)
        set_workspace_store(store)
        self.assertGreaterEqual(LATEST_SCHEMA_VERSION, 9)
        self.assertEqual(store.schema_version, LATEST_SCHEMA_VERSION)
        notes, _ = store.list_credit_notes_for_month("122026")
        self.assertEqual(
            [n.credit_note_no for n in notes], ["CN-2627-0007", "CN-2627-0008"]
        )
        conn = sqlite3.connect(str(db))
        try:
            rows = conn.execute(
                "SELECT note_key, credit_note_no FROM sales_credit_note_numbers "
                "ORDER BY note_key"
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(
            rows,
            [
                ("6001|rto", "CN-2627-0007"),
                ("6002|refund", "CN-2627-0008"),
            ],
        )

    def test_16_v8_summary_only_month_not_silently_replaced(self) -> None:
        self._set_profile()
        old_summary = SalesReconSummary(
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            total_orders=120,
            prepaid_orders=120,
            cod_orders=0,
            delivered_or_dispatched_orders=0,
            rto_orders=0,
            cancelled_or_unshipped_orders=0,
        )
        self.store.save_sales_recon(
            old_summary,
            seller_state="MH",
            recon_date=date(2026, 11, 30),
            return_period="112026",
        )
        rows = []
        ships = []
        rzps = []
        for idx in range(35):
            name = f"#7{idx:03d}"
            day = f"2026-11-{(idx % 25) + 1:02d}"
            rows.extend(shopify_order(name, day, "1050.00", "50.00"))
            ships.append(shipment(name, "1050.00", shipped=day))
            rzps.append(payment(name, "1050.00"))
        blocked = self._save_sales(rows, ships, rzps, recon_date="2026-11-30")
        self.assertEqual(blocked.status_code, 422, blocked.text)
        body = blocked.json()
        self.assertEqual(body.get("error_code"), "OLD_MONTH_WOULD_BE_REPLACED")
        self.assertEqual(body.get("months"), ["112026"])
        self.assertEqual(
            body.get("error"),
            "November 2026 was saved by an older Lemon version with 120 orders. "
            "This upload has 35 orders for that month and would replace it. "
            "Upload the full month, or confirm that you want to replace it.",
        )
        latest = self.store.get_latest_sales_summary(return_period="112026")
        assert latest is not None
        self.assertEqual(latest[0].total_orders, 120)
        conn = sqlite3.connect(str(self.store.db_path))
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM sales_orders WHERE return_period = '112026'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

        replaced = self._save_sales(
            rows,
            ships,
            rzps,
            recon_date="2026-11-30",
            replace_old_months=True,
        )
        self.assertEqual(replaced.status_code, 200, replaced.text)
        latest2 = self.store.get_latest_sales_summary(return_period="112026")
        assert latest2 is not None
        self.assertEqual(latest2[0].total_orders, 35)

    def test_reset_isolation_and_recalculate_api(self) -> None:
        rows = shopify_order("#6401", "2026-12-05", "1050.00", "50.00", state="")
        ships = [shipment("#6401", "1050.00")]
        rzps = [payment("#6401", "1050.00")]
        self._save_sales(rows, ships, rzps)
        fixed = self._save_order_fixes([{"order_id": "#6401", "buyer_state": "KA"}])
        self.assertEqual(fixed.status_code, 200, fixed.text)
        recalculated = self.store.recalculate_sales_months(["122026"])
        self.assertIn("122026", recalculated)
        self.assertFalse(
            any(e.code == "MISSING_BUYER_STATE" for e in recalculated["122026"].exceptions)
        )
        # A month without stored orders is left alone.
        self.assertEqual(self.store.recalculate_sales_months(["102026"]), {})


class TestSavingStaysFastWithManyMonths(_BaseCase):
    def test_an_order_is_found_by_its_number_not_by_reading_every_month(self) -> None:
        # Each uploaded order, parcel and payment is looked up in all other months. Without an
        # index on the number, saving 1,500 orders took 0.7 s in new books and 9.6 s after a year.
        conn = sqlite3.connect(str(self.store.db_path))
        try:
            for table, key in (
                ("sales_orders", "order_key"),
                ("sales_shipments", "order_key"),
                ("sales_settlements", "entity_key"),
            ):
                plan = conn.execute(
                    f"EXPLAIN QUERY PLAN SELECT 1 FROM {table} "  # noqa: S608 - fixed names
                    f"WHERE company_id = ? AND {key} = ? AND return_period != ?",
                    ("default", "#1", "122026"),
                ).fetchall()
                self.assertIn(f"{key}=?", plan[0][-1])
        finally:
            conn.close()


class TestCreditNoteInAnotherMonth(_BaseCase):
    def _return(self, period: str) -> dict:
        response = self.client.post(
            f"/api/v1/filing/prepare/{period}",
            json={"as_of_date": "2027-01-05"},
            headers=self.headers,
        )
        return response.json()

    def _codes(self, body: dict) -> set[str]:
        return {problem["code"] for problem in body["exceptions"]}

    def test_a_product_without_tax_code_does_not_block_the_month(self) -> None:
        self._set_profile()
        rows = shopify_order(
            "#6601",
            "2026-12-05",
            "2100.00",
            "100.00",
            state="KA",
            lines=[("Cotton Tee", "1050.00", "TEE-1", 1), ("Mystery item", "1050.00", "X-2", 1)],
        )
        returned = shipment(
            "#6601", "2100.00", status="RTO Delivered", RTO_Delivered_Date="2026-12-15"
        )
        self._save_sales(rows, [returned], [payment("#6601", "2100.00")])
        code = self.client.post(
            "/api/v1/hsn/overrides",
            json={"sku": "TEE-1", "hsn_code": "61091000"},
            headers=self.headers,
        )
        self.assertEqual(code.status_code, 200, code.text)
        notes, _ = self.store.list_credit_notes_for_month("122026")
        self.assertEqual(
            sorted((line.hsn_code, str(line.taxable_value)) for line in notes[0].tax_lines),
            [("", "1000.00"), ("61091000", "1000.00")],
        )
        body = self._return("122026")
        self.assertNotIn("DUPLICATE_OUTWARD_DOC_NO", self._codes(body))
        self.assertEqual(body["safe_end_state"], "auto_verified", body["exceptions"])

    def test_the_question_is_in_the_return_with_the_credit_note(self) -> None:
        # Sold in October. The file has no refund date, so the note is from the upload day.
        self._set_profile()
        rows = shopify_order(
            "#6602",
            "2026-10-14",
            "2230.00",
            "230.00",
            state="KA",
            lines=[("Cotton Tee", "1050.00", "TEE-1", 1), ("Face Serum", "1180.00", "SER-1", 1)],
            status="partially_refunded",
            Refunded_Amount="600.00",
            Tax_1_Name="IGST 5%",
            Tax_1_Value="50.00",
            Tax_2_Name="IGST 18%",
            Tax_2_Value="180.00",
        )
        self._save_sales(
            rows,
            [shipment("#6602", "2230.00", shipped="2026-10-15")],
            [payment("#6602", "2230.00")],
            recon_date="2026-12-23",
        )
        october, december = self._return("102026"), self._return("122026")
        self.assertNotIn("MIXED_RATE_REFUND_SPLIT", self._codes(october))
        self.assertEqual(october["safe_end_state"], "auto_verified", october["exceptions"])
        self.assertIn("MIXED_RATE_REFUND_SPLIT", self._codes(december))
        self.assertEqual(december["safe_end_state"], "needs_review")

        answer = self._save_order_fixes([{"order_id": "#6602", "refund_item": "TEE-1"}])
        self.assertEqual(answer.status_code, 200, answer.text)
        december = self._return("122026")
        self.assertNotIn("MIXED_RATE_REFUND_SPLIT", self._codes(december))
        rows_filed = [
            (row["rt"], row["txval"], row["iamt"]) for row in december["gstr1_payload"]["b2cs"]
        ]
        self.assertEqual(rows_filed, [("5", "-571.43", "-28.57")])


class TestMigrationResetBackupRestoreAndPrivacy(_BaseCase):
    def test_18_reset_backup_restore_both_new_tables(self) -> None:
        rows = shopify_order("#8001", "2026-12-05", "1050.00", "50.00", state="")
        ships = [shipment("#8001", "1050.00", status="RTO Delivered", RTO_Delivered_Date="2026-12-12")]
        rzps = [payment("#8001", "1050.00")]
        self._save_sales(rows, ships, rzps)
        fixed = self._save_order_fixes([{"order_id": "#8001", "buyer_state": "KA"}])
        self.assertEqual(fixed.status_code, 200, fixed.text)

        zip_bytes, meta = self.store.create_backup_zip()
        self.assertGreaterEqual(meta["counts"]["sales_order_fixes"], 1)
        self.assertGreaterEqual(meta["counts"]["sales_credit_note_numbers"], 1)

        reset = self.client.post(
            "/api/v1/workspace/reset", json={"confirm": True}, headers=self.headers
        )
        self.assertEqual(reset.status_code, 200, reset.text)
        conn = sqlite3.connect(str(self.store.db_path))
        try:
            for table, sql in (
                ("sales_order_fixes", "SELECT COUNT(*) FROM sales_order_fixes"),
                (
                    "sales_credit_note_numbers",
                    "SELECT COUNT(*) FROM sales_credit_note_numbers",
                ),
            ):
                count = conn.execute(sql).fetchone()[0]
                self.assertEqual(count, 0, table)
        finally:
            conn.close()
        listed = self.client.get(
            "/api/v1/workspace/sales/order-fixes", headers=self.headers
        ).json()
        self.assertEqual(listed["fixes"], [])

        restored = self.store.restore_from_backup_zip(zip_bytes)
        self.assertEqual(restored["integrity_check"], "ok")
        self.assertGreaterEqual(restored["counts"]["sales_order_fixes"], 1)
        self.assertGreaterEqual(restored["counts"]["sales_credit_note_numbers"], 1)
        listed_after = self.client.get(
            "/api/v1/workspace/sales/order-fixes", headers=self.headers
        ).json()
        self.assertEqual(len(listed_after["fixes"]), 1)
        self.assertEqual(listed_after["fixes"][0]["order_id"], "#8001")

    def test_19_second_company_isolation(self) -> None:
        self.store.create_company(
            CompanyCreateRequest(
                company_id="second",
                brand_name="Second Brand",
                gstin="27AABCL1234C1Z4",
                state_code="MH",
                entity_type=EntityType.PRIVATE_LIMITED,
                prior_fy_turnover_inr=Decimal("15000000.00"),
            )
        )
        rows = shopify_order("#9001", "2026-12-05", "1050.00", "50.00", state="")
        ships = [shipment("#9001", "1050.00", status="RTO Delivered", RTO_Delivered_Date="2026-12-12")]
        rzps = [payment("#9001", "1050.00")]
        saved = self._save_sales(rows, ships, rzps, company_id="default")
        self.assertIn(saved.status_code, (200, 422), saved.text)
        fixed = self._save_order_fixes(
            [{"order_id": "#9001", "buyer_state": "KA"}], company_id="default"
        )
        self.assertEqual(fixed.status_code, 200, fixed.text)

        # Second company cannot see fixes/orders/numbers of the default company.
        fixes_second = self.client.get(
            "/api/v1/workspace/sales/order-fixes",
            params={"company_id": "second"},
            headers=self.headers,
        )
        self.assertEqual(fixes_second.status_code, 200, fixes_second.text)
        self.assertEqual(fixes_second.json()["fixes"], [])
        orders_second = self.client.get(
            "/api/v1/workspace/sales/orders",
            params={"company_id": "second"},
            headers=self.headers,
        )
        self.assertEqual(orders_second.status_code, 200, orders_second.text)
        self.assertEqual(orders_second.json()["orders"], [])
        notes_second, _ = self.store.list_credit_notes_for_month(
            "122026", company_id="second"
        )
        self.assertEqual(notes_second, [])
        products_second = self.client.get(
            "/api/v1/workspace/sales/products",
            params={"company_id": "second"},
            headers=self.headers,
        )
        self.assertEqual(products_second.status_code, 200, products_second.text)
        self.assertEqual(products_second.json()["products"], [])

        # Unknown order cannot be fixed in the second company.
        cross = self._save_order_fixes(
            [{"order_id": "#9001", "buyer_state": "KA"}], company_id="second"
        )
        self.assertEqual(cross.status_code, 422, cross.text)

    def test_21_database_file_is_private_and_env_folder_mode_preserved(self) -> None:
        env_dir = self.tmp_path / "env_books"
        default_dir = self.tmp_path / "default_data"
        old_umask = os.umask(0)
        try:
            env_dir.mkdir(mode=0o755)
            default_dir.mkdir(mode=0o755)
        finally:
            os.umask(old_umask)
        posix_modes = os.name != "nt"
        if posix_modes:
            self.assertEqual(stat.S_IMODE(env_dir.stat().st_mode), 0o755)
        env_db = env_dir / "lemon.db"
        with patch.dict(os.environ, {"LEMON_DB_PATH": str(env_db)}):
            if posix_modes:
                store = WorkspaceStore(env_db)
                self.assertEqual(stat.S_IMODE(env_db.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(env_dir.stat().st_mode), 0o755)
                self.assertEqual(store.schema_version, LATEST_SCHEMA_VERSION)
            else:
                with patch("src.db.base.os.chmod") as chmod_mock:
                    store = WorkspaceStore(env_db)
                    requested = [
                        (str(call.args[0]), call.args[1])
                        for call in chmod_mock.call_args_list
                    ]
                    self.assertTrue(
                        any(mode == 0o600 for _path, mode in requested)
                    )
                    self.assertFalse(
                        any(
                            mode == 0o700 and Path(path) == env_dir
                            for path, mode in requested
                        )
                    )
                    self.assertEqual(store.schema_version, LATEST_SCHEMA_VERSION)

        default_db = default_dir / "lemon.db"
        with patch.dict(
            os.environ,
            {"LEMON_DB_PATH": "", "LEMON_DATA_DIR": str(default_dir)},
        ):
            if posix_modes:
                WorkspaceStore(default_db)
                self.assertEqual(stat.S_IMODE(default_db.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(default_dir.stat().st_mode), 0o700)
            else:
                with patch("src.db.base.os.chmod") as chmod_mock:
                    WorkspaceStore(default_db)
                    requested = [
                        (str(call.args[0]), call.args[1])
                        for call in chmod_mock.call_args_list
                    ]
                    self.assertTrue(
                        any(mode == 0o600 for _path, mode in requested)
                    )
                    self.assertTrue(
                        any(
                            mode == 0o700 and Path(path) == default_dir
                            for path, mode in requested
                        )
                    )

    def test_migration_v9_skips_clashing_backfill_rows(self) -> None:
        db = self.tmp_path / "v8_clash.db"
        summary = SalesReconSummary(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            total_orders=2,
            prepaid_orders=2,
            cod_orders=0,
            delivered_or_dispatched_orders=0,
            rto_orders=2,
            cancelled_or_unshipped_orders=0,
            credit_notes=(
                CreditNote(
                    credit_note_no="CN-2627-0001",
                    credit_note_date=date(2026, 12, 12),
                    original_order_id="#7001",
                    reason="RTO Delivered — Section 34 CGST Act Sales Return",
                    supply_type=TaxSupplyType.INTRA_STATE,
                    taxable_value=Decimal("1000.00"),
                    cgst=Decimal("25.00"),
                    sgst=Decimal("25.00"),
                    total_value=Decimal("1050.00"),
                ),
                CreditNote(
                    credit_note_no="CN-2627-0001",
                    credit_note_date=date(2026, 12, 13),
                    original_order_id="#7002",
                    reason="RTO Delivered — Section 34 CGST Act Sales Return",
                    supply_type=TaxSupplyType.INTRA_STATE,
                    taxable_value=Decimal("1000.00"),
                    cgst=Decimal("25.00"),
                    sgst=Decimal("25.00"),
                    total_value=Decimal("1050.00"),
                ),
            ),
        )
        conn = sqlite3.connect(str(db), isolation_level=None)
        try:
            for spec in MIGRATIONS[:8]:
                conn.execute("BEGIN IMMEDIATE")
                spec.apply(conn)
                conn.execute(f"PRAGMA user_version = {spec.version}")
                if spec.version >= 2:
                    conn.execute(
                        "INSERT OR REPLACE INTO schema_migrations "
                        "(version, name, applied_at, pre_migration_snapshot) "
                        "VALUES (?, ?, '2026-12-01T00:00:00+00:00', '')",
                        (spec.version, spec.name),
                    )
                conn.execute("COMMIT")
            conn.execute(
                "INSERT INTO sales_recon_runs (run_id, company_id, return_period, recon_date, "
                "seller_state, safe_end_state, net_gst_sales_total, cod_pending_total, "
                "bank_received_total, summary_json, created_at) "
                "VALUES ('SAL-CLASH', 'default', '122026', '2026-12-31', 'MH', "
                "'auto_verified', '0.00', '0.00', '0.00', ?, "
                "'2026-12-31T00:00:00+00:00')",
                (summary.model_dump_json(),),
            )
            # Also insert a malformed summary run that must never crash migration.
            conn.execute(
                "INSERT INTO sales_recon_runs (run_id, company_id, return_period, recon_date, "
                "seller_state, safe_end_state, net_gst_sales_total, cod_pending_total, "
                "bank_received_total, summary_json, created_at) "
                "VALUES ('SAL-BAD', 'default', '102026', '2026-10-31', 'MH', "
                "'auto_verified', '0.00', '0.00', '0.00', '{not-json', "
                "'2026-10-31T00:00:00+00:00')"
            )
        finally:
            conn.close()
        store = WorkspaceStore(db)
        self.assertEqual(store.schema_version, LATEST_SCHEMA_VERSION)
        conn = sqlite3.connect(str(db))
        try:
            rows = conn.execute(
                "SELECT note_key, credit_note_no FROM sales_credit_note_numbers ORDER BY note_key"
            ).fetchall()
            biz_ok = conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(biz_ok, "ok")
        self.assertEqual(rows, [("7001|rto", "CN-2627-0001")])

    def test_22_rcm_plain_english_says_row_4a2_for_imported_services(self) -> None:
        resp = self.client.post(
            "/api/v1/audit/rcm-check",
            json={"usd_amount": "39.00", "fx_rate": "85.00"},
            headers=self.headers,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        text = resp.json()["plain_english"]
        self.assertIn("4(A)(2)", text)
        self.assertNotIn("4(A)(3)", text)


class TestEngineOrderRefundAndRegistryUnit(unittest.TestCase):
    def test_credit_note_registry_used_instead_of_allocator(self) -> None:
        rows = shopify_order("#9101", "2026-12-05", "1050.00", "50.00")
        ships = [
            shipment(
                "#9101",
                "1050.00",
                status="RTO Delivered",
                RTO_Delivered_Date="2026-12-12",
            )
        ]
        orders = read_shopify_orders(shopify_csv(rows))
        calls: list[tuple[str, date, bool]] = []

        def registry(key: str, when: date, estimated: bool):
            calls.append((key, when, estimated))
            return ("CN-TEST-0009", date(2026, 12, 20), False)

        summary = reconcile_d2c_sales(
            orders=orders,
            shipments=read_shiprocket_shipments(shiprocket_csv(ships)),
            settlements=[],
            seller_state="MH",
            recon_date=date(2026, 12, 31),
            credit_note_registry=registry,
        )
        self.assertEqual(len(summary.credit_notes), 1)
        cn = summary.credit_notes[0]
        self.assertEqual(cn.credit_note_no, "CN-TEST-0009")
        self.assertEqual(cn.credit_note_date, date(2026, 12, 20))
        self.assertFalse(cn.date_is_estimated)
        self.assertEqual(calls[0][0], "9101|rto")
        self.assertFalse(calls[0][2])

    def test_refund_item_star_and_key_engine_behaviour(self) -> None:
        rows = shopify_order(
            "#9201",
            "2026-12-05",
            "2230.00",
            "230.00",
            status="partially_refunded",
            Refunded_Amount="1050.00",
            lines=[
                ("Cotton Tee", "1050.00", "TEE-1", 1),
                ("Serum", "1180.00", "SER-1", 1),
            ],
        )
        orders = read_shopify_orders(shopify_csv(rows))
        orders = [orders[0].model_copy(update={"refund_item": "*"})]
        overrides = {
            "TEE-1": SKUHsnOverrideRecord(
                override_id="ovr-tee",
                company_id="default",
                sku="TEE-1",
                hsn_code="610910",
            ),
            "SER-1": SKUHsnOverrideRecord(
                override_id="ovr-ser",
                company_id="default",
                sku="SER-1",
                hsn_code="330300",
            ),
        }
        summary = reconcile_d2c_sales(
            orders=orders,
            shipments=read_shiprocket_shipments(
                shiprocket_csv([shipment("#9201", "2230.00")])
            ),
            settlements=[],
            seller_state="MH",
            recon_date=date(2026, 12, 31),
            sku_overrides=overrides,
        )
        self.assertNotIn(
            "MIXED_RATE_REFUND_SPLIT", {e.code for e in summary.exceptions}
        )
        self.assertEqual(len(summary.credit_notes), 1)
        self.assertEqual(len(summary.credit_notes[0].tax_lines), 2)


if __name__ == "__main__":
    unittest.main()
