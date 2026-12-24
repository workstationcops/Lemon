"""Sprint W2-Sales acceptance tests: month splitting, merges, per-rate GST, legal invoices, bank auto-opening & marketplace persistence."""

from __future__ import annotations

import csv
import io
import re
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.migrations import LATEST_SCHEMA_VERSION, MIGRATIONS, get_schema_version
from src.db.store import WorkspaceStore
from src.engine.reconcile_sales import (
    VALID_GST_RATE_SLABS,
    reconcile_d2c_sales,
    sanitize_gst_invoice_number,
)
from src.export.gstn_gstr1 import (
    build_gstn_gstr1_payload,
    validate_gstn_gstr1_payload,
)
from src.ingest.bank_csv import infer_opening_balance, parse_bank_statement_csv
from src.ingest.shiprocket_csv import read_shiprocket_shipments
from src.schema import (
    GSPOutwardSupplyLine,
    PaymentMode,
    SKUHsnOverrideRecord,
    SKUHsnOverrideUpsertRequest,
    SafeEndState,
    ShopifyOrder,
    ShopifyOrderLine,
    ShopifyTaxLine,
    TriageBucket,
)

ROOT = Path(__file__).resolve().parents[1]
HDFC_SAMPLE = ROOT / "datasets" / "sample_banking" / "hdfc_dec_2026_statement.csv"
REGEX_INVOICE = re.compile(r"^[A-Za-z0-9/-]{1,16}$")

SHOPIFY_COLUMNS = [
    "Name",
    "Created at",
    "Financial Status",
    "Fulfillment Status",
    "Payment Method",
    "Shipping Province",
    "Shipping Country",
    "Buyer GSTIN",
    "Subtotal",
    "Shipping",
    "Discount Amount",
    "Taxes",
    "Total",
    "Refunded Amount",
    "Currency",
    "Lineitem quantity",
    "Lineitem name",
    "Lineitem price",
    "Lineitem sku",
    "Lineitem discount",
    "HSN",
]

SHIPROCKET_COLUMNS = [
    "Channel Order ID",
    "AWB Code",
    "Courier Company",
    "Status",
    "Payment Mode",
    "Order Total",
    "COD Amount",
    "Remitted Amount",
    "Remittance UTR",
    "Remittance Date",
    "Forward Freight",
    "RTO Freight",
    "Weight Discrepancy",
    "Shipped Date",
    "RTO Delivered Date",
]

RAZORPAY_COLUMNS = [
    "entity_id",
    "order_receipt",
    "type",
    "amount",
    "fee",
    "tax",
    "credit",
    "debit",
    "settlement_utr",
    "settled_at",
]


def _csv(columns: list[str], rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, columns, extrasaction="raise")
    writer.writeheader()
    for row in rows:
        writer.writerow({col: row.get(col, "") for col in columns})
    return buf.getvalue()


def _order_rows(
    name: str,
    created: str,
    *,
    state: str = "MH",
    gstin: str = "",
    subtotal: str = "1000.00",
    taxes: str = "50.00",
    total: str = "1050.00",
    lines: list[dict[str, str]] | None = None,
    financial_status: str = "paid",
) -> list[dict[str, str]]:
    line_specs = lines or [
        {"name": "Cotton Tee", "price": subtotal, "sku": "TEE-1", "qty": "1", "hsn": "610910"}
    ]
    rows: list[dict[str, str]] = []
    for idx, line in enumerate(line_specs):
        row: dict[str, str] = {
            "Name": name,
            "Created at": created,
            "Lineitem quantity": line.get("qty", "1"),
            "Lineitem name": line.get("name", "Cotton Tee"),
            "Lineitem price": line.get("price", subtotal),
            "Lineitem sku": line.get("sku", "TEE-1"),
            "Lineitem discount": line.get("discount", "0.00"),
            "HSN": line.get("hsn", "610910"),
        }
        if idx == 0:
            row.update(
                {
                    "Financial Status": financial_status,
                    "Fulfillment Status": "fulfilled",
                    "Payment Method": "Razorpay",
                    "Shipping Province": state,
                    "Shipping Country": "IN",
                    "Buyer GSTIN": gstin,
                    "Subtotal": subtotal,
                    "Shipping": "0.00",
                    "Discount Amount": "0.00",
                    "Taxes": taxes,
                    "Total": total,
                    "Refunded Amount": "0.00",
                    "Currency": "INR",
                }
            )
        rows.append(row)
    return rows


def _bundle_for_specs(specs: list[dict[str, str]]) -> tuple[str, str, str]:
    """Build Shopify + Shiprocket + Razorpay CSVs for simple single-line orders."""
    shopify_rows: list[dict[str, str]] = []
    ship_rows: list[dict[str, str]] = []
    rzp_rows: list[dict[str, str]] = []
    for spec in specs:
        name = spec["name"]
        created = spec["created"]
        total = spec.get("total", "1050.00")
        extra = {k: v for k, v in spec.items() if k not in {"name", "created"}}
        shopify_rows.extend(_order_rows(name, created, **extra))
        key = name.lstrip("#")
        base_date = date.fromisoformat(created[:10])
        ship_rows.append(
            {
                "Channel Order ID": name,
                "AWB Code": f"AWB{key}",
                "Courier Company": "Delhivery",
                "Status": "Delivered",
                "Payment Mode": "Prepaid",
                "Order Total": total,
                "COD Amount": "0.00",
                "Remitted Amount": "0.00",
                "Remittance UTR": "",
                "Remittance Date": "",
                "Forward Freight": "0.00",
                "RTO Freight": "0.00",
                "Weight Discrepancy": "0.00",
                "Shipped Date": (base_date + timedelta(days=1)).isoformat(),
                "RTO Delivered Date": "",
            }
        )
        rzp_rows.append(
            {
                "entity_id": f"pay_{key}",
                "order_receipt": name,
                "type": "payment",
                "amount": total,
                "fee": "0.00",
                "tax": "0.00",
                "credit": total,
                "debit": "0.00",
                "settlement_utr": f"UTR{key}",
                "settled_at": (base_date + timedelta(days=2)).isoformat(),
            }
        )
    return (
        _csv(SHOPIFY_COLUMNS, shopify_rows),
        _csv(SHIPROCKET_COLUMNS, ship_rows),
        _csv(RAZORPAY_COLUMNS, rzp_rows),
    )


AMAZON_MTR_HEADER = [
    "Seller GSTIN",
    "Invoice Number",
    "Invoice Date",
    "Transaction Type",
    "Order ID",
    "Order Date",
    "Shipment ID",
    "SKU",
    "HSN/SAC",
    "Quantity",
    "Warehouse ID",
    "Ship From State",
    "Ship To State",
    "Customer Bill To GSTID",
    "Invoice Amount",
    "Tax Exclusive Gross",
    "Total Tax Amount",
    "CGST Tax",
    "SGST Tax",
    "UTGST Tax",
    "IGST Tax",
    "Compensatory Cess Tax",
    "Credit Note No",
    "TCS CGST Amount",
    "TCS SGST Amount",
    "TCS IGST Amount",
]

FLIPKART_SALES_HEADER = [
    "Seller GSTIN",
    "Order ID",
    "Order Item ID",
    "Buyer Invoice ID (Invoice Number)",
    "Buyer Invoice Date",
    "Order Date",
    "Event Type",
    "Event Sub Type",
    "SKU",
    "FSN",
    "HSN Code (HSN/SAC)",
    "Item Quantity",
    "Order Shipped From State",
    "Customer's Delivery State",
    "Customer's GSTIN",
    "Final Invoice Amount (Buyer Invoice Amount)",
    "Taxable Value (Final Invoice Amount -Taxes)",
    "IGST Amount (Rs.)",
    "CGST Amount (Rs.)",
    "SGST Amount (Rs.)",
    "Luxury Cess Amount (Rs.)",
    "TCS IGST Amount (Rs.)",
    "TCS CGST Amount (Rs.)",
    "TCS SGST Amount (Rs.)",
    "TDS 194O Amount (Rs.)",
    "Commission",
    "Fixed Fee",
    "Collection Fee",
    "Shipping Fee",
    "Reverse Shipping Fee",
    "Taxes on Marketplace Fee (GST)",
    "Bank Settlement Value (Settlement)",
]


def _amazon_clean_csv() -> tuple[str, str]:
    mtr = _csv(
        AMAZON_MTR_HEADER,
        [
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Invoice Number": "INV-AMZ-1",
                "Invoice Date": "01/04/2026",
                "Transaction Type": "Shipment",
                "Order ID": "AMZ-1001",
                "Order Date": "31/03/2026",
                "Shipment ID": "SHP-AMZ-1",
                "SKU": "SKU-A",
                "HSN/SAC": "610910",
                "Quantity": "1",
                "Warehouse ID": "WH-MH",
                "Ship From State": "MH",
                "Ship To State": "KA",
                "Invoice Amount": "105000.00",
                "Tax Exclusive Gross": "100000.00",
                "Total Tax Amount": "5000.00",
                "IGST Tax": "5000.00",
                "TCS IGST Amount": "500.00",
            }
        ],
    )
    settlement_rows = [
        [
            "Settlement ID",
            "Settlement Start Date",
            "Settlement End Date",
            "Deposit Date",
            "Total Amount",
            "Currency",
            "Transaction Type",
            "Order ID",
            "SKU",
            "Posted Date",
            "Amount Type",
            "Amount Description",
            "Amount",
        ],
        [
            "SET-APR-1",
            "30.03.2026",
            "31.03.2026",
            "31.03.2026 19:30:00 UTC",
            "86700.00",
            "INR",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
        ],
    ]
    details = [
        ("Order", "AMZ-1001", "SKU-A", "ItemPrice", "Principal", "100000.00"),
        ("Order", "AMZ-1001", "SKU-A", "ItemPrice", "Tax", "5000.00"),
        ("Order", "AMZ-1001", "SKU-A", "ItemFees", "Commission", "-15000.00"),
        ("Order", "AMZ-1001", "SKU-A", "ItemFees", "GST on Commission", "-2700.00"),
        ("Order", "AMZ-1001", "SKU-A", "ItemWithheldTax", "TCS IGST", "-500.00"),
        ("Order", "AMZ-1001", "SKU-A", "ItemWithheldTax", "TDS Section 194-O", "-100.00"),
    ]
    for tx_type, order_id, sku, amount_type, description, amount in details:
        settlement_rows.append(
            [
                "",
                "",
                "",
                "",
                "",
                "",
                tx_type,
                order_id,
                sku,
                "31.03.2026 19:30:00 UTC",
                amount_type,
                description,
                amount,
            ]
        )
    buf = io.StringIO()
    csv.writer(buf, delimiter="\t", lineterminator="\n").writerows(settlement_rows)
    return mtr, buf.getvalue()


def _flipkart_clean_csv() -> str:
    return _csv(
        FLIPKART_SALES_HEADER,
        [
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Order ID": "OD1001",
                "Order Item ID": "OD1001-1",
                "Buyer Invoice ID (Invoice Number)": "FLK-INV-1001",
                "Buyer Invoice Date": "2026-03-31T19:30:00Z",
                "Order Date": "31/03/2026",
                "Event Type": "Sale",
                "Event Sub Type": "Sale",
                "SKU": "SKU-A",
                "FSN": "FSN1",
                "HSN Code (HSN/SAC)": "610910",
                "Item Quantity": "1",
                "Order Shipped From State": "MAHARASHTRA",
                "Customer's Delivery State": "KARNATAKA",
                "Customer's GSTIN": "",
                "Final Invoice Amount (Buyer Invoice Amount)": "105000.00",
                "Taxable Value (Final Invoice Amount -Taxes)": "100000.00",
                "IGST Amount (Rs.)": "5000.00",
                "CGST Amount (Rs.)": "0",
                "SGST Amount (Rs.)": "0",
                "Luxury Cess Amount (Rs.)": "0",
                "TCS IGST Amount (Rs.)": "500.00",
                "TCS CGST Amount (Rs.)": "0",
                "TCS SGST Amount (Rs.)": "0",
                "TDS 194O Amount (Rs.)": "100.00",
                "Commission": "-10000.00",
                "Fixed Fee": "-500.00",
                "Collection Fee": "-200.00",
                "Shipping Fee": "-300.00",
                "Reverse Shipping Fee": "0",
                "Taxes on Marketplace Fee (GST)": "-1980.00",
                "Bank Settlement Value (Settlement)": "91420.00",
            }
        ],
    )


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "w2_sales.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.headers = {"X-Lemon-CSRF": token}

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def _save_sales(self, shopify_csv: str, ship_csv: str = "", rzp_csv: str = "", **extra):
        payload = {
            "seller_state": "MH",
            "shopify_csv": shopify_csv,
            "shiprocket_csv": ship_csv,
            "razorpay_csv": rzp_csv,
        }
        payload.update(extra)
        return self.client.post("/api/v1/workspace/sales/save", json=payload, headers=self.headers)


class TestW2SalesMonthsAndMerging(_StoreCase):
    def test_multi_month_shopify_orders_split_by_ist_order_date(self) -> None:
        specs = [
            {"name": "#7001", "created": "2026-11-15 10:00:00 +0530"},
            {"name": "#7002", "created": "2026-12-05 10:00:00 +0530"},
            {"name": "#7003", "created": "2027-01-05 10:00:00 +0530"},
        ]
        shopify_csv, ship_csv, rzp_csv = _bundle_for_specs(specs)
        resp = self._save_sales(shopify_csv, ship_csv, rzp_csv)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["affected_periods"], ["112026", "122026", "012027"])
        self.assertEqual(
            body["orders_merged_by_period"],
            {"112026": 1, "122026": 1, "012027": 1},
        )
        self.assertEqual(body["return_period"], "012027")
        self.assertEqual(body["workspace"]["active_return_period"], "012027")

        for period, expected_order in (
            ("112026", "#7001"),
            ("122026", "#7002"),
            ("012027", "#7003"),
        ):
            latest = self.store.get_latest_sales_summary(return_period=period)
            self.assertIsNotNone(latest, period)
            summary, _, _ = latest
            self.assertEqual(summary.total_orders, 1, period)
            self.assertEqual(summary.net_gst_sales_total, Decimal("1050.00"), period)
            self.assertEqual(len(summary.outward_lines), 1, period)
            self.assertEqual(summary.outward_lines[0].invoice_number, expected_order[1:])
        self.assertIsNone(self.store.get_latest_sales_summary(return_period="102026"))

    def test_ui_shaped_november_upload_lands_in_november_not_today_month(self) -> None:
        specs = [
            {"name": "#8001", "created": "2026-11-10 10:00:00 +0530"},
            {"name": "#8002", "created": "2026-11-11 10:00:00 +0530"},
            {"name": "#8003", "created": "2026-11-12 10:00:00 +0530"},
        ]
        shopify_csv, ship_csv, rzp_csv = _bundle_for_specs(specs)
        resp = self._save_sales(shopify_csv, ship_csv, rzp_csv)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["affected_periods"], ["112026"])
        self.assertEqual(body["return_period"], "112026")
        self.assertEqual(body["workspace"]["active_return_period"], "112026")
        self.assertEqual(body["workspace"]["latest_sales_recon"]["return_period"], "112026")
        latest_nov = self.store.get_latest_sales_summary(return_period="112026")
        self.assertIsNotNone(latest_nov)
        assert latest_nov is not None
        self.assertEqual(latest_nov[0].total_orders, 3)
        self.assertIsNone(self.store.get_latest_sales_summary(return_period="122026"))

    def test_two_uploads_same_month_merge_by_normalized_order_number(self) -> None:
        first_specs = [
            {"name": f"#{1001 + i}", "created": f"2026-12-0{i + 1} 10:00:00 +0530"}
            for i in range(5)
        ]
        shopify1, ship1, rzp1 = _bundle_for_specs(first_specs)
        resp1 = self._save_sales(shopify1, ship1, rzp1)
        self.assertEqual(resp1.status_code, 200, resp1.text)
        self.assertEqual(resp1.json()["orders_merged_by_period"], {"122026": 5})
        self.assertEqual(resp1.json()["summary"]["net_gst_sales_total"], "5250.00")

        second_specs = [
            {"name": f"#{1006 + i}", "created": f"2026-12-1{i} 10:00:00 +0530"}
            for i in range(3)
        ]
        shopify2, ship2, rzp2 = _bundle_for_specs(second_specs)
        resp2 = self._save_sales(shopify2, ship2, rzp2)
        self.assertEqual(resp2.status_code, 200, resp2.text)
        body2 = resp2.json()
        self.assertEqual(body2["orders_merged_by_period"], {"122026": 8})
        self.assertEqual(body2["summary"]["total_orders"], 8)
        self.assertEqual(body2["summary"]["net_gst_sales_total"], "8400.00")
        latest = self.store.get_latest_sales_summary(return_period="122026")
        self.assertIsNotNone(latest)
        assert latest is not None
        self.assertEqual(latest[0].total_orders, 8)
        self.assertEqual(latest[0].net_gst_sales_total, Decimal("8400.00"))

        # Re-uploading #1001 updates it in place (no duplicate) with new value.
        updated_shopify, updated_ship, updated_rzp = _bundle_for_specs(
            [
                {
                    "name": "#1001",
                    "created": "2026-12-01 10:00:00 +0530",
                    "subtotal": "2000.00",
                    "taxes": "100.00",
                    "total": "2100.00",
                }
            ]
        )
        # Replace the old razorpay entity id with the same normalized key so merge is idempotent.
        updated_rzp = updated_rzp.replace("pay_1001", "pay_1001")
        resp3 = self._save_sales(updated_shopify, updated_ship, updated_rzp)
        self.assertEqual(resp3.status_code, 200, resp3.text)
        body3 = resp3.json()
        self.assertEqual(body3["orders_merged_by_period"], {"122026": 8})
        self.assertEqual(body3["summary"]["total_orders"], 8)
        self.assertEqual(body3["summary"]["net_gst_sales_total"], "9450.00")
        conn = sqlite3.connect(str(self.store.db_path))
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM sales_orders WHERE return_period = '122026'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 8)

    def test_bad_empty_and_header_only_csv_rejected_without_touching_saved_month(self) -> None:
        specs = [{"name": "#1001", "created": "2026-12-05 10:00:00 +0530"}]
        shopify_csv, ship_csv, rzp_csv = _bundle_for_specs(specs)
        ok = self._save_sales(shopify_csv, ship_csv, rzp_csv)
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(ok.json()["summary"]["total_orders"], 1)

        empty = self._save_sales("")
        self.assertEqual(empty.status_code, 422)
        empty_body = empty.json()
        self.assertEqual(empty_body["safe_end_state"], "hard_integrity_block")
        self.assertEqual(empty_body["error_code"], "EMPTY_FILE")
        self.assertTrue(empty_body["error"])

        header_only = self._save_sales(_csv(SHOPIFY_COLUMNS, []))
        self.assertEqual(header_only.status_code, 422)
        self.assertEqual(header_only.json()["error_code"], "NO_ORDERS")
        self.assertEqual(header_only.json()["safe_end_state"], "hard_integrity_block")

        wrong = self._save_sales(ship_csv)
        self.assertEqual(wrong.status_code, 422)
        self.assertEqual(wrong.json()["error_code"], "WRONG_FILE")

        garbage = self._save_sales("a,b,c\n1,2,3\n")
        self.assertEqual(garbage.status_code, 422)
        self.assertEqual(garbage.json()["safe_end_state"], "hard_integrity_block")

        # Existing December data remains completely untouched.
        latest = self.store.get_latest_sales_summary(return_period="122026")
        self.assertIsNotNone(latest)
        assert latest is not None
        self.assertEqual(latest[0].total_orders, 1)
        self.assertEqual(latest[0].net_gst_sales_total, Decimal("1050.00"))
        conn = sqlite3.connect(str(self.store.db_path))
        try:
            count = conn.execute(
                "SELECT COUNT(*) FROM sales_orders WHERE return_period = '122026'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 1)


class TestW2SalesPerRateAndInvoiceRules(_StoreCase):
    def test_mixed_rate_cart_emits_one_line_per_gst_slab(self) -> None:
        rows = _order_rows(
            "#2001",
            "2026-12-05 10:00:00 +0530",
            subtotal="2230.00",
            taxes="230.00",
            total="2230.00",
            lines=[
                {"name": "Cotton Tee", "price": "1050.00", "sku": "TEE-1", "qty": "1", "hsn": "610910"},
                {"name": "Perfume", "price": "1180.00", "sku": "PRF-1", "qty": "1", "hsn": "330300"},
            ],
        )
        shopify_csv = _csv(SHOPIFY_COLUMNS, rows)
        ship_csv = _csv(
            SHIPROCKET_COLUMNS,
            [
                {
                    "Channel Order ID": "#2001",
                    "AWB Code": "AWB2001",
                    "Courier Company": "Delhivery",
                    "Status": "Delivered",
                    "Payment Mode": "Prepaid",
                    "Order Total": "2230.00",
                    "COD Amount": "0.00",
                    "Remitted Amount": "0.00",
                    "Forward Freight": "0.00",
                    "RTO Freight": "0.00",
                    "Weight Discrepancy": "0.00",
                    "Shipped Date": "2026-12-06",
                }
            ],
        )
        rzp_csv = _csv(
            RAZORPAY_COLUMNS,
            [
                {
                    "entity_id": "pay_2001",
                    "order_receipt": "#2001",
                    "type": "payment",
                    "amount": "2230.00",
                    "fee": "0.00",
                    "tax": "0.00",
                    "credit": "2230.00",
                    "debit": "0.00",
                    "settlement_utr": "UTR2001",
                    "settled_at": "2026-12-07",
                }
            ],
        )
        resp = self._save_sales(shopify_csv, ship_csv, rzp_csv)
        self.assertEqual(resp.status_code, 200, resp.text)
        summary = resp.json()["summary"]
        self.assertEqual(summary["safe_end_state"], "auto_verified")
        lines = summary["outward_lines"]
        self.assertEqual(len(lines), 2)
        rates = sorted(Decimal(str(line["gst_rate_pct"])) for line in lines)
        self.assertEqual(rates, [Decimal("5.00"), Decimal("18.00")])
        self.assertTrue(all(Decimal(str(line["gst_rate_pct"])) in VALID_GST_RATE_SLABS for line in lines))
        self.assertNotIn(Decimal("11.50"), rates)
        by_rate = {Decimal(str(line["gst_rate_pct"])): line for line in lines}
        self.assertEqual(Decimal(str(by_rate[Decimal("5.00")]["taxable_value"])), Decimal("1000.00"))
        self.assertEqual(Decimal(str(by_rate[Decimal("5.00")]["cgst"])), Decimal("25.00"))
        self.assertEqual(Decimal(str(by_rate[Decimal("5.00")]["sgst"])), Decimal("25.00"))
        self.assertEqual(Decimal(str(by_rate[Decimal("18.00")]["taxable_value"])), Decimal("1000.00"))
        self.assertEqual(Decimal(str(by_rate[Decimal("18.00")]["cgst"])), Decimal("90.00"))
        self.assertEqual(Decimal(str(by_rate[Decimal("18.00")]["sgst"])), Decimal("90.00"))
        self.assertEqual(
            sum(Decimal(str(line["taxable_value"])) for line in lines), Decimal("2000.00")
        )
        self.assertEqual(
            sum(
                Decimal(str(line["cgst"])) + Decimal(str(line["sgst"])) + Decimal(str(line["igst"]))
                for line in lines
            ),
            Decimal("230.00"),
        )
        self.assertEqual(by_rate[Decimal("5.00")]["hsn_code"], "610910")
        self.assertEqual(by_rate[Decimal("18.00")]["hsn_code"], "330300")

        payload = build_gstn_gstr1_payload(
            gstin="27AABCL1234C1Z4",
            fp="122026",
            lines=[
                GSPOutwardSupplyLine.model_validate(line) for line in lines
            ],
        )
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        b2cs_rates = sorted(row["rt"] for row in payload["b2cs"])
        self.assertEqual(b2cs_rates, ["18", "5"])

        # End-to-end filing prepare must NOT falsely raise DUPLICATE_OUTWARD_DOC_NO
        # when one invoice has distinct GST-rate lines (5% tee + 18% perfume).
        prof = self.client.post(
            "/api/v1/workspace/profile",
            json={
                "brand_name": "Mixed Cart Brand Pvt Ltd",
                "brand_gstin": "27AABCL1234C1Z4",
                "brand_state": "MH",
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
            headers=self.headers,
        )
        self.assertEqual(prof.status_code, 200, prof.text)
        prep = self.client.post(
            "/api/v1/filing/prepare/122026",
            json={"as_of_date": "2027-01-05"},
            headers=self.headers,
        )
        self.assertEqual(prep.status_code, 200, prep.text)
        prep_body = prep.json()
        self.assertEqual(prep_body["safe_end_state"], "auto_verified")
        self.assertNotIn(
            "DUPLICATE_OUTWARD_DOC_NO",
            {ex["code"] for ex in prep_body.get("exceptions", [])},
        )
        self.assertEqual(
            sorted(row["rt"] for row in prep_body["gstr1_payload"]["b2cs"]),
            ["18", "5"],
        )
        self.assertEqual(
            sorted(row["hsn_sc"] for row in prep_body["gstr1_payload"]["hsn"]["hsn_b2c"]),
            ["330300", "610910"],
        )

    def test_mixed_rate_cart_resolves_from_line_tax_rate_and_sku_overrides(self) -> None:
        order = ShopifyOrder(
            order_id="#2002",
            order_date=date(2026, 12, 5),
            subtotal=Decimal("2230.00"),
            taxes=Decimal("230.00"),
            total=Decimal("2230.00"),
            buyer_state="MH",
            lines=(
                ShopifyOrderLine(
                    sku="TEE-1",
                    title="Tee",
                    unit_price=Decimal("1050.00"),
                    tax_rate_pct=Decimal("5"),
                ),
                ShopifyOrderLine(
                    sku="PRF-1",
                    title="Perfume",
                    unit_price=Decimal("1180.00"),
                    tax_rate_pct=Decimal("18"),
                ),
            ),
        )
        summary = reconcile_d2c_sales(
            orders=[order],
            shipments=[],
            settlements=[],
            seller_state="MH",
            recon_date=date(2026, 12, 31),
        )
        outward = [line for line in summary.outward_lines if line.doc_date == date(2026, 12, 5)]
        self.assertEqual(len(outward), 2)
        self.assertEqual(
            sorted(line.gst_rate_pct for line in outward if line.gst_rate_pct is not None),
            [Decimal("5.00"), Decimal("18.00")],
        )

        # Shopify tax_lines alone can resolve a mixed-rate cart deterministically.
        tax_line_order = ShopifyOrder(
            order_id="#2004",
            order_date=date(2026, 12, 5),
            subtotal=Decimal("2230.00"),
            taxes=Decimal("230.00"),
            total=Decimal("2230.00"),
            buyer_state="MH",
            tax_lines=(
                ShopifyTaxLine(name="GST 5%", rate_pct=Decimal("5"), amount=Decimal("50.00")),
                ShopifyTaxLine(name="GST 18%", rate_pct=Decimal("18"), amount=Decimal("180.00")),
            ),
            lines=(
                ShopifyOrderLine(sku="TEE-1", title="Tee", unit_price=Decimal("1050.00")),
                ShopifyOrderLine(
                    sku="PRF-1", title="Perfume", unit_price=Decimal("1180.00")
                ),
            ),
        )
        tax_line_summary = reconcile_d2c_sales(
            orders=[tax_line_order],
            shipments=[],
            settlements=[],
            seller_state="MH",
            recon_date=date(2026, 12, 31),
        )
        self.assertEqual(
            sorted(
                line.gst_rate_pct
                for line in tax_line_summary.outward_lines
                if line.gst_rate_pct is not None
            ),
            [Decimal("5.00"), Decimal("18.00")],
        )

        # SKU overrides resolve rates when the CSV has no HSN column.
        override = self.store.upsert_sku_hsn_override(
            SKUHsnOverrideUpsertRequest(sku="TEE-OVR", hsn_code="610910")
        )
        self.assertEqual(override.sku, "TEE-OVR")
        self.store.upsert_sku_hsn_override(
            SKUHsnOverrideUpsertRequest(sku="PRF-OVR", hsn_code="330300")
        )
        rows = _order_rows(
            "#2003",
            "2026-12-05 10:00:00 +0530",
            subtotal="2230.00",
            taxes="230.00",
            total="2230.00",
            lines=[
                {"name": "Tee", "price": "1050.00", "sku": "TEE-OVR", "qty": "1", "hsn": ""},
                {"name": "Perfume", "price": "1180.00", "sku": "PRF-OVR", "qty": "1", "hsn": ""},
            ],
        )
        # Remove blank HSN values so the parser only sees SKU overrides.
        shopify_csv = _csv(SHOPIFY_COLUMNS, rows)
        ship_csv = _csv(
            SHIPROCKET_COLUMNS,
            [
                {
                    "Channel Order ID": "#2003",
                    "AWB Code": "AWB2003",
                    "Status": "Delivered",
                    "Payment Mode": "Prepaid",
                    "Courier Company": "Delhivery",
                    "Order Total": "2230.00",
                    "Forward Freight": "0.00",
                    "RTO Freight": "0.00",
                    "Weight Discrepancy": "0.00",
                    "Shipped Date": "2026-12-06",
                }
            ],
        )
        rzp_csv = _csv(
            RAZORPAY_COLUMNS,
            [
                {
                    "entity_id": "pay_2003",
                    "order_receipt": "#2003",
                    "type": "payment",
                    "amount": "2230.00",
                    "fee": "0.00",
                    "tax": "0.00",
                    "credit": "2230.00",
                    "debit": "0.00",
                    "settlement_utr": "UTR2003",
                    "settled_at": "2026-12-07",
                }
            ],
        )
        resp = self._save_sales(shopify_csv, ship_csv, rzp_csv)
        self.assertEqual(resp.status_code, 200, resp.text)
        rates = sorted(
            Decimal(str(line["gst_rate_pct"])) for line in resp.json()["summary"]["outward_lines"]
        )
        self.assertEqual(rates, [Decimal("5.00"), Decimal("18.00")])

    def test_illegal_blended_gst_rate_quarantined_needs_review(self) -> None:
        # 11.5% blended tax with no item breakdown must NEVER be emitted outward.
        order = ShopifyOrder(
            order_id="#3001",
            order_date=date(2026, 12, 5),
            subtotal=Decimal("2230.00"),
            taxes=Decimal("230.00"),
            total=Decimal("2230.00"),
            buyer_state="MH",
            lines=(
                ShopifyOrderLine(
                    sku="UNKNOWN-1",
                    title="Mixed cart",
                    unit_price=Decimal("2230.00"),
                ),
            ),
        )
        summary = reconcile_d2c_sales(
            orders=[order],
            shipments=[],
            settlements=[],
            seller_state="MH",
            recon_date=date(2026, 12, 31),
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(summary.outward_lines, ())
        slab_errors = [
            ex for ex in summary.exceptions if ex.code == "ILLEGAL_GST_RATE_SLAB"
        ]
        self.assertEqual(len(slab_errors), 1)
        self.assertEqual(slab_errors[0].severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(slab_errors[0].bucket, TriageBucket.C)
        self.assertIn("11.5", slab_errors[0].narration)
        accounts = {posting.account for posting in summary.trial_balance}
        self.assertNotIn("Output_CGST", accounts)
        self.assertNotIn("Output_SGST", accounts)
        self.assertNotIn("Output_IGST", accounts)
        self.assertIn("Sales_Tax_Suspense", accounts)
        self.assertEqual(
            sum((p.dr for p in summary.trial_balance), Decimal("0.00")),
            sum((p.cr for p in summary.trial_balance), Decimal("0.00")),
        )

    def test_invalid_custom_override_rate_is_quarantined(self) -> None:
        override_map = {
            "BAD-SKU": SKUHsnOverrideRecord(
                override_id="ovr-bad",
                company_id="default",
                sku="BAD-SKU",
                hsn_code="610910",
                custom_gst_rate=Decimal("0.115"),
            )
        }
        order = ShopifyOrder(
            order_id="#3002",
            order_date=date(2026, 12, 5),
            subtotal=Decimal("1000.00"),
            taxes=Decimal("115.00"),
            total=Decimal("1115.00"),
            buyer_state="MH",
            lines=(
                ShopifyOrderLine(
                    sku="BAD-SKU",
                    title="Odd rate item",
                    unit_price=Decimal("1000.00"),
                    hsn_code="610910",
                ),
            ),
        )
        summary = reconcile_d2c_sales(
            orders=[order],
            shipments=[],
            settlements=[],
            seller_state="MH",
            recon_date=date(2026, 12, 31),
            sku_overrides=override_map,
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(summary.outward_lines, ())
        self.assertIn("ILLEGAL_GST_RATE_SLAB", {ex.code for ex in summary.exceptions})

    def test_legal_invoice_number_sanitizer_rules(self) -> None:
        cases = {
            "#1001": "1001",
            " #1001 ": "1001",
            "INV/2026/001": "INV/2026/001",
            "inv 2026! 001": "INV-2026-001",
            "###": "INV",
        }
        for raw, expected in cases.items():
            got = sanitize_gst_invoice_number(raw)
            self.assertEqual(got, expected, raw)
            self.assertRegex(got, REGEX_INVOICE)
            self.assertNotIn("#", got)
        long_a = sanitize_gst_invoice_number("#VERY-LONG-ORDER-NUMBER-0001")
        long_b = sanitize_gst_invoice_number("#VERY-LONG-ORDER-NUMBER-0002")
        self.assertRegex(long_a, REGEX_INVOICE)
        self.assertRegex(long_b, REGEX_INVOICE)
        self.assertNotEqual(long_a, long_b)
        self.assertEqual(long_a, sanitize_gst_invoice_number("#VERY-LONG-ORDER-NUMBER-0001"))

    def test_shopify_invoice_numbers_legal_and_table13_groups_consecutive_range(self) -> None:
        specs = [
            {"name": f"#{1001 + i}", "created": f"2026-12-0{i + 1} 10:00:00 +0530"}
            for i in range(5)
        ]
        shopify_csv, ship_csv, rzp_csv = _bundle_for_specs(specs)
        resp = self._save_sales(shopify_csv, ship_csv, rzp_csv)
        self.assertEqual(resp.status_code, 200, resp.text)
        summary = resp.json()["summary"]
        self.assertEqual(len(summary["outward_lines"]), 5)
        doc_nos = [line["doc_no"] for line in summary["outward_lines"]]
        invoice_numbers = [line["invoice_number"] for line in summary["outward_lines"]]
        self.assertEqual(doc_nos, [str(1001 + i) for i in range(5)])
        self.assertEqual(invoice_numbers, doc_nos)
        for doc in doc_nos:
            self.assertRegex(doc, REGEX_INVOICE)
            self.assertNotIn("#", doc)

        lines = [GSPOutwardSupplyLine.model_validate(line) for line in summary["outward_lines"]]
        payload = build_gstn_gstr1_payload(
            gstin="27AABCL1234C1Z4", fp="122026", lines=lines
        )
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        doc_det = {entry["doc_num"]: entry for entry in payload["doc_issue"]["doc_det"]}
        inv_docs = doc_det[1]["docs"]
        self.assertEqual(len(inv_docs), 1)
        row = inv_docs[0]
        self.assertEqual(row["from"], "1001")
        self.assertEqual(row["to"], "1005")
        self.assertEqual(row["totnum"], 5)
        self.assertEqual(row["cancel"], 0)
        self.assertEqual(row["net_issue"], 5)

    def test_table13_groups_only_consecutive_numeric_suffixes(self) -> None:
        def line(doc_no: str) -> GSPOutwardSupplyLine:
            return GSPOutwardSupplyLine(
                doc_no=doc_no,
                supply_kind="b2c",
                place_of_supply="27",
                taxable_value=Decimal("1000.00"),
                cgst=Decimal("25.00"),
                sgst=Decimal("25.00"),
                doc_date=date(2026, 12, 5),
                hsn_code="610910",
            )

        payload = build_gstn_gstr1_payload(
            gstin="27AABCL1234C1Z4",
            fp="122026",
            lines=[
                line("INV-2001"),
                line("INV-2002"),
                line("INV-2005"),
            ],
            cancelled_doc_nos=["INV-2002"],
        )
        self.assertEqual(validate_gstn_gstr1_payload(payload), [])
        doc_det = {entry["doc_num"]: entry for entry in payload["doc_issue"]["doc_det"]}
        rows = doc_det[1]["docs"]
        self.assertEqual(len(rows), 2)
        first, second = sorted(rows, key=lambda r: r["from"])
        self.assertEqual(first["from"], "INV-2001")
        self.assertEqual(first["to"], "INV-2002")
        self.assertEqual(first["totnum"], 2)
        self.assertEqual(first["cancel"], 1)
        self.assertEqual(first["net_issue"], 1)
        self.assertEqual(second["from"], "INV-2005")
        self.assertEqual(second["to"], "INV-2005")
        self.assertEqual(second["totnum"], 1)
        self.assertEqual(second["cancel"], 0)
        self.assertEqual(second["net_issue"], 1)

    def test_credit_note_carries_legal_invoice_number(self) -> None:
        order = ShopifyOrder(
            order_id="#1004",
            order_date=date(2026, 12, 5),
            subtotal=Decimal("1000.00"),
            taxes=Decimal("50.00"),
            total=Decimal("1050.00"),
            buyer_state="MH",
            payment_mode=PaymentMode.PREPAID,
            lines=(
                ShopifyOrderLine(
                    sku="TEE-1",
                    title="Tee",
                    unit_price=Decimal("1000.00"),
                    hsn_code="610910",
                ),
            ),
        )
        ship = read_shiprocket_shipments(
            _csv(
                SHIPROCKET_COLUMNS,
                [
                    {
                        "Channel Order ID": "#1004",
                        "AWB Code": "AWB1004",
                        "Courier Company": "Delhivery",
                        "Status": "RTO Delivered",
                        "Payment Mode": "Prepaid",
                        "Order Total": "1050.00",
                        "Forward Freight": "0.00",
                        "RTO Freight": "0.00",
                        "Shipped Date": "2026-12-06",
                        "RTO Delivered Date": "2026-12-12",
                    }
                ],
            )
        )
        summary = reconcile_d2c_sales(
            orders=[order],
            shipments=ship,
            settlements=[],
            seller_state="MH",
            recon_date=date(2026, 12, 31),
        )
        self.assertEqual(len(summary.credit_notes), 1)
        cn = summary.credit_notes[0]
        self.assertRegex(cn.credit_note_no, REGEX_INVOICE)
        self.assertEqual(cn.invoice_number, "1004")
        self.assertRegex(cn.invoice_number, REGEX_INVOICE)


class TestW2BankAutoOpeningAndPersistence(_StoreCase):
    def test_infer_opening_balance_helper(self) -> None:
        hdfc_csv = HDFC_SAMPLE.read_text(encoding="utf-8")
        rows, errors = parse_bank_statement_csv(hdfc_csv)
        self.assertEqual(errors, [])
        self.assertGreater(len(rows), 0)
        self.assertEqual(infer_opening_balance(rows), Decimal("250000.00"))
        no_balance = [
            row.model_copy(update={"balance": None}) for row in rows
        ]
        self.assertIsNone(infer_opening_balance(no_balance))
        cc = parse_bank_statement_csv(
            "Date,Narration,Debit,Credit,Balance\n"
            "05/12/2026,CASH WITHDRAWAL,100.00,,-50100.00\n"
        )[0]
        self.assertEqual(infer_opening_balance(cc), Decimal("-50000.00"))

    def test_hdfc_and_icici_upload_without_opening_balance_auto_infers_and_persists(self) -> None:
        hdfc_csv = HDFC_SAMPLE.read_text(encoding="utf-8")
        r_hdfc = self.client.post(
            "/api/v1/banking/upload-csv",
            files={"file": ("hdfc.csv", hdfc_csv.encode("utf-8-sig"), "text/csv")},
            data={"brand_name": "Audit Brand", "bank_name": "HDFC Bank"},
            headers=self.headers,
        )
        self.assertIn(r_hdfc.status_code, (200, 422), r_hdfc.text)
        hdfc_body = r_hdfc.json()
        hdfc_res = hdfc_body.get("result", hdfc_body)
        self.assertNotEqual(hdfc_res["safe_end_state"], "hard_integrity_block")
        self.assertEqual(hdfc_res["computed_closing_balance"], "129021.41")
        hdfc_codes = {e["code"] for e in hdfc_res["exceptions"]}
        self.assertNotIn("BANK_RUNNING_BALANCE_MISMATCH", hdfc_codes)
        self.assertNotIn("BANK_OPENING_BALANCE_UNSAFE", hdfc_codes)
        self.assertEqual(hdfc_res["rows_processed"], 9)

        icici_csv = (
            "Transaction Date,Value Date,Description,Cheque No,Debit,Credit,Balance\n"
            "01/12/2026,01/12/2026,NEFT CR-RAZORPAY SOFTWARE-UTR1,,,10000.00,110000.00\n"
            "02/12/2026,02/12/2026,UPI/RENT PAYMENT,,5000.00,,105000.00\n"
        )
        r_icici = self.client.post(
            "/api/v1/banking/upload-csv",
            files={"file": ("icici.csv", icici_csv.encode("utf-8"), "text/csv")},
            data={
                "brand_name": "Audit Brand",
                "bank_name": "ICICI Bank",
                "opening_balance": "",
            },
            headers=self.headers,
        )
        self.assertIn(r_icici.status_code, (200, 422), r_icici.text)
        icici_body = r_icici.json()
        icici_res = icici_body.get("result", icici_body)
        self.assertEqual(icici_res["computed_closing_balance"], "105000.00")
        icici_codes = {e["code"] for e in icici_res["exceptions"]}
        self.assertNotIn("BANK_RUNNING_BALANCE_MISMATCH", icici_codes)

        r_runs = self.client.get("/api/v1/banking/runs", headers=self.headers)
        self.assertEqual(r_runs.status_code, 200, r_runs.text)
        runs_body = r_runs.json()
        self.assertGreaterEqual(runs_body["count"], 2)
        runs = runs_body["runs"]
        hdfc_run = next(r for r in runs if r["bank_name"] == "HDFC Bank")
        self.assertEqual(hdfc_run["opening_balance"], "250000.00")
        self.assertEqual(hdfc_run["closing_balance"], "129021.41")
        self.assertEqual(hdfc_run["return_period"], "122026")
        icici_run = next(r for r in runs if r["bank_name"] == "ICICI Bank")
        self.assertEqual(icici_run["opening_balance"], "100000.00")
        self.assertEqual(icici_run["closing_balance"], "105000.00")

        # Explicit 0.00 is still respected and flags genuine balance mismatch.
        r_explicit = self.client.post(
            "/api/v1/banking/upload-csv",
            files={"file": ("icici.csv", icici_csv.encode("utf-8"), "text/csv")},
            data={
                "brand_name": "Audit Brand",
                "bank_name": "ICICI Bank",
                "opening_balance": "0.00",
            },
            headers=self.headers,
        )
        self.assertEqual(r_explicit.status_code, 422)
        explicit_res = r_explicit.json().get("result", r_explicit.json())
        self.assertEqual(explicit_res["safe_end_state"], "hard_integrity_block")
        self.assertIn(
            "BANK_RUNNING_BALANCE_MISMATCH",
            {e["code"] for e in explicit_res["exceptions"]},
        )

    def test_garbage_bank_csv_rejected_422_without_saving_run(self) -> None:
        before = self.client.get("/api/v1/banking/runs", headers=self.headers).json()["count"]
        r_garbage = self.client.post(
            "/api/v1/banking/upload-csv",
            files={"file": ("garbage.csv", b"a,b,c\n1,2,3\n", "text/csv")},
            data={"brand_name": "Audit Brand", "bank_name": "HDFC Bank"},
            headers=self.headers,
        )
        self.assertEqual(r_garbage.status_code, 422)
        body = r_garbage.json()
        self.assertEqual(body["safe_end_state"], "hard_integrity_block")
        self.assertIn("bank statement header", body["error"].lower())
        after = self.client.get("/api/v1/banking/runs", headers=self.headers).json()["count"]
        self.assertEqual(after, before)


class TestW2MarketplacePersistenceAndUI(_StoreCase):
    def test_amazon_and_flipkart_imports_persist_runs_and_outward_lines(self) -> None:
        mtr_csv, settlement_tsv = _amazon_clean_csv()
        r_amz = self.client.post(
            "/api/v1/multichannel/import-csv",
            json={
                "channel": "amazon_in",
                "tax_report_csv": mtr_csv,
                "settlement_csv": settlement_tsv,
                "brand_name": "Lemon Apparel Studio Pvt. Ltd.",
                "return_period": "042026",
                "recon_date": "2026-04-30",
                "aato_inr": "65000000.00",
                "registered_state_gstins": {
                    "MH": "27AABCL1234C1Z4",
                    "KA": "29AABCL1234C1Z0",
                },
            },
            headers=self.headers,
        )
        self.assertEqual(r_amz.status_code, 200, r_amz.text)
        self.assertEqual(r_amz.json()["safe_end_state"], "auto_verified")

        fk_csv = _flipkart_clean_csv()
        r_fk = self.client.post(
            "/api/v1/multichannel/import-csv",
            json={
                "channel": "flipkart",
                "tax_report_csv": fk_csv,
                "brand_name": "Lemon Apparel Studio Pvt. Ltd.",
                "return_period": "042026",
                "recon_date": "2026-04-30",
                "aato_inr": "65000000.00",
                "registered_state_gstins": {
                    "MH": "27AABCL1234C1Z4",
                    "KA": "29AABCL1234C1Z0",
                },
            },
            headers=self.headers,
        )
        self.assertEqual(r_fk.status_code, 200, r_fk.text)
        self.assertEqual(r_fk.json()["safe_end_state"], "auto_verified")

        runs = self.store.list_marketplace_sales_runs(return_period="042026")
        self.assertEqual(len(runs), 2)
        self.assertEqual({run.channel for run in runs}, {"amazon_in", "flipkart"})
        self.assertTrue(all(run.outward_lines for run in runs))

        lines = self.store.get_period_marketplace_outward_lines("042026")
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertRegex(line.doc_no, REGEX_INVOICE)
            self.assertRegex(line.invoice_number, REGEX_INVOICE)
            self.assertIn(line.gst_rate_pct, VALID_GST_RATE_SLABS)
            self.assertGreater(line.taxable_value, Decimal("0.00"))
        r_runs = self.client.get(
            "/api/v1/multichannel/runs",
            params={"return_period": "042026"},
            headers=self.headers,
        )
        self.assertEqual(r_runs.status_code, 200, r_runs.text)
        runs_body = r_runs.json()
        self.assertGreaterEqual(runs_body["count"], 2)
        channels = {run["channel"] for run in runs_body["runs"]}
        self.assertEqual(channels, {"amazon_in", "flipkart"})
        self.assertTrue(all(run["outward_lines_count"] >= 1 for run in runs_body["runs"]))

        # Empty import is not persisted.
        before = len(self.store.list_marketplace_sales_runs())
        r_empty = self.client.post(
            "/api/v1/multichannel/import-csv",
            json={
                "channel": "amazon_in",
                "tax_report_csv": "Invoice Date,Taxable Value,Order ID\n",
                "return_period": "042026",
                "recon_date": "2026-04-30",
            },
            headers=self.headers,
        )
        self.assertEqual(r_empty.status_code, 422)
        self.assertEqual(len(self.store.list_marketplace_sales_runs()), before)

        # save_to_workspace=false suppresses persistence.
        r_nosave = self.client.post(
            "/api/v1/multichannel/import-csv",
            json={
                "channel": "amazon_in",
                "tax_report_csv": mtr_csv,
                "settlement_csv": settlement_tsv,
                "brand_name": "Lemon Apparel Studio Pvt. Ltd.",
                "return_period": "052026",
                "recon_date": "2026-05-31",
                "aato_inr": "65000000.00",
                "registered_state_gstins": {
                    "MH": "27AABCL1234C1Z4",
                    "KA": "29AABCL1234C1Z0",
                },
                "save_to_workspace": False,
            },
            headers=self.headers,
        )
        self.assertEqual(r_nosave.status_code, 200, r_nosave.text)
        self.assertEqual(self.store.get_period_marketplace_outward_lines("052026"), [])


class TestW2MigrationV8(unittest.TestCase):
    def test_migration_v7_to_v8_preserves_existing_rows_and_creates_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "v7.db"
            conn = sqlite3.connect(str(db), isolation_level=None)
            try:
                for spec in MIGRATIONS[:7]:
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
                    "VALUES ('SAL-OLD', 'default', '122026', '2026-12-31', 'MH', "
                    "'auto_verified', '1050.00', '0.00', '1050.00', '{}', '2026-12-31T00:00:00+00:00')"
                )
                conn.execute(
                    "INSERT OR IGNORE INTO workspace_meta (meta_key, meta_value) "
                    "VALUES ('active_company_id', 'default')"
                )
            finally:
                conn.close()
            self.assertEqual(get_schema_version(db), 7)

            store = WorkspaceStore(db)
            self.assertEqual(store.schema_version, LATEST_SCHEMA_VERSION)
            self.assertGreaterEqual(LATEST_SCHEMA_VERSION, 9)
            self.assertEqual(get_schema_version(db), LATEST_SCHEMA_VERSION)
            self.assertIsNotNone(store.last_migration_snapshot)
            assert store.last_migration_snapshot is not None
            self.assertEqual(get_schema_version(store.last_migration_snapshot), 7)
            conn = sqlite3.connect(str(db))
            try:
                tables = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                for table in (
                    "sales_orders",
                    "sales_shipments",
                    "sales_settlements",
                    "bank_recon_runs",
                    "marketplace_sales_runs",
                    "sales_order_fixes",
                    "sales_credit_note_numbers",
                ):
                    self.assertIn(table, tables)
                preserved = conn.execute(
                    "SELECT COUNT(*) FROM sales_recon_runs WHERE run_id = 'SAL-OLD'"
                ).fetchone()[0]
                self.assertEqual(preserved, 1)
                version_row = conn.execute(
                    "SELECT MAX(version) FROM schema_migrations"
                ).fetchone()[0]
                self.assertEqual(version_row, LATEST_SCHEMA_VERSION)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
