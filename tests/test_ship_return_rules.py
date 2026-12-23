"""Sprint return-rules tests: plain-English filing notes, credit choices, late bills, negative months."""

from __future__ import annotations

import base64
import csv
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.gst import validate_gstin
from src.export.ca_pack import export_gstr3b_ca_summary_json
from src.schema import UnifiedFilingPrepareRequest
from tests.ship_builders import (
    payment,
    razorpay_csv,
    shipment,
    shiprocket_csv,
    shopify_csv,
    shopify_order,
)

BRAND_GSTIN = "27AABCL1234C1Z4"
ZERO = Decimal("0.00")

AMAZON_MTR_HEADER = [
    "Seller Gstin", "Invoice Number", "Invoice Date", "Transaction Type", "Order Id",
    "Shipment Id", "Shipment Date", "Order Date", "Quantity", "Item Description", "Asin",
    "Hsn/sac", "Sku", "Ship From State", "Ship To State", "Ship To Country",
    "Invoice Amount", "Tax Exclusive Gross", "Total Tax Amount", "Cgst Rate", "Sgst Rate",
    "Igst Rate", "Cgst Tax", "Sgst Tax", "Igst Tax", "Principal Amount",
    "Principal Amount Basis", "Warehouse Id", "Fulfillment Channel", "Credit Note No",
    "Credit Note Date", "Customer Bill To Gstid",
]
FLIPKART_HEADER = [
    "Seller GSTIN", "Order ID", "Order Item ID", "Buyer Invoice ID (Invoice Number)",
    "Buyer Invoice Date", "Order Date", "Event Type", "Event Sub Type", "SKU", "FSN",
    "HSN Code (HSN/SAC)", "Item Quantity", "Order Shipped From State",
    "Customer's Delivery State", "Customer's GSTIN",
    "Final Invoice Amount (Buyer Invoice Amount)",
    "Taxable Value (Final Invoice Amount -Taxes)", "IGST Amount (Rs.)", "CGST Amount (Rs.)",
    "SGST Amount (Rs.)", "Luxury Cess Amount (Rs.)", "TCS IGST Amount (Rs.)",
    "TCS CGST Amount (Rs.)", "TCS SGST Amount (Rs.)", "TDS 194O Amount (Rs.)", "Commission",
    "Fixed Fee", "Collection Fee", "Shipping Fee", "Reverse Shipping Fee",
    "Taxes on Marketplace Fee (GST)", "Bank Settlement Value (Settlement)",
]


def _mk_gstin(state: str = "27", pan: str = "AABCF1234C") -> str:
    for ch in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        candidate = f"{state}{pan}1Z{ch}"
        if validate_gstin(candidate).valid:
            return candidate
    raise AssertionError("could not build a valid GSTIN")


def _amazon_row(
    *,
    invoice: str,
    invoice_date: str,
    txn: str = "Shipment",
    order_id: str = "",
    hsn: str = "61091000",
    taxable: str = "1000.00",
    cgst: str = "25.00",
    sgst: str = "25.00",
    igst: str = "0.00",
    cess: str = "0.00",
    ship_from: str = "MH",
    ship_to: str = "MH",
    seller_gstin: str = BRAND_GSTIN,
    buyer_gstin: str = "",
    credit_note_no: str = "",
    credit_note_date: str = "",
    quantity: str = "1",
) -> dict[str, str]:
    total_tax = Decimal(cgst) + Decimal(sgst) + Decimal(igst) + Decimal(cess)
    total = Decimal(taxable) + total_tax
    return {
        "Seller Gstin": seller_gstin,
        "Invoice Number": invoice,
        "Invoice Date": invoice_date,
        "Transaction Type": txn,
        "Order Id": order_id or f"ORD-{invoice}",
        "Shipment Id": f"SHP-{invoice}",
        "Shipment Date": invoice_date,
        "Order Date": invoice_date,
        "Quantity": quantity,
        "Item Description": "Cotton Tee",
        "Asin": "B00TEST",
        "Hsn/sac": hsn,
        "Sku": "SKU-A",
        "Ship From State": ship_from,
        "Ship To State": ship_to,
        "Ship To Country": "IN",
        "Invoice Amount": f"{total:.2f}",
        "Tax Exclusive Gross": taxable,
        "Total Tax Amount": f"{total_tax:.2f}",
        "Cgst Rate": "",
        "Sgst Rate": "",
        "Igst Rate": "",
        "Cgst Tax": cgst,
        "Sgst Tax": sgst,
        "Igst Tax": igst,
        "Principal Amount": taxable,
        "Principal Amount Basis": taxable,
        "Warehouse Id": "WH-1",
        "Fulfillment Channel": "FBA",
        "Credit Note No": credit_note_no,
        "Credit Note Date": credit_note_date,
        "Customer Bill To Gstid": buyer_gstin,
    }


def _flipkart_row(
    *,
    invoice: str,
    invoice_date: str,
    event: str = "Sale",
    sub_type: str = "Sale",
    order_id: str = "OD1",
    item_id: str = "OD1-1",
    hsn: str = "61091000",
    taxable: str = "1000.00",
    cgst: str = "25.00",
    sgst: str = "25.00",
    igst: str = "0.00",
    seller_gstin: str = BRAND_GSTIN,
    ship_from: str = "MH",
    ship_to: str = "MH",
    buyer_gstin: str = "",
    quantity: str = "1",
) -> dict[str, str]:
    total_tax = Decimal(cgst) + Decimal(sgst) + Decimal(igst)
    total = Decimal(taxable) + total_tax
    return {
        "Seller GSTIN": seller_gstin,
        "Order ID": order_id,
        "Order Item ID": item_id,
        "Buyer Invoice ID (Invoice Number)": invoice,
        "Buyer Invoice Date": invoice_date,
        "Order Date": invoice_date,
        "Event Type": event,
        "Event Sub Type": sub_type,
        "SKU": "SKU-A",
        "FSN": "FSN1",
        "HSN Code (HSN/SAC)": hsn,
        "Item Quantity": quantity,
        "Order Shipped From State": ship_from,
        "Customer's Delivery State": ship_to,
        "Customer's GSTIN": buyer_gstin,
        "Final Invoice Amount (Buyer Invoice Amount)": f"{total:.2f}",
        "Taxable Value (Final Invoice Amount -Taxes)": taxable,
        "IGST Amount (Rs.)": igst,
        "CGST Amount (Rs.)": cgst,
        "SGST Amount (Rs.)": sgst,
        "Luxury Cess Amount (Rs.)": "0",
        "TCS IGST Amount (Rs.)": "0",
        "TCS CGST Amount (Rs.)": "0",
        "TCS SGST Amount (Rs.)": "0",
        "TDS 194O Amount (Rs.)": "0",
        "Commission": "0",
        "Fixed Fee": "0",
        "Collection Fee": "0",
        "Shipping Fee": "0",
        "Reverse Shipping Fee": "0",
        "Taxes on Marketplace Fee (GST)": "0",
        "Bank Settlement Value (Settlement)": "0",
    }


def _mkt_csv(columns: list[str], rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, columns, extrasaction="raise", lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({col: row.get(col, "") for col in columns})
    return buf.getvalue()


def _gstr2b_json(
    entries: list[dict[str, str]],
    *,
    period: str = "122026",
    gstin: str = BRAND_GSTIN,
) -> str:
    by_supplier: dict[tuple[str, str], list[dict[str, str]]] = {}
    order: list[tuple[str, str]] = []
    for entry in entries:
        key = (entry["ctin"], entry.get("trdnm", ""))
        if key not in by_supplier:
            by_supplier[key] = []
            order.append(key)
        by_supplier[key].append(entry)
    b2b = []
    for ctin, trdnm in order:
        invs = []
        for e in by_supplier[(ctin, trdnm)]:
            tax = Decimal(e.get("igst", "0.00")) + Decimal(e.get("cgst", "0.00")) + Decimal(
                e.get("sgst", "0.00")
            )
            invs.append(
                {
                    "inum": e["inum"],
                    "dt": e["dt"],
                    "pos": e.get("pos", "27"),
                    "rev": e.get("rev", "N"),
                    "itcavl": e.get("itcavl", "Y"),
                    "txval": e.get("txval", "0.00"),
                    "igst": e.get("igst", "0.00"),
                    "cgst": e.get("cgst", "0.00"),
                    "sgst": e.get("sgst", "0.00"),
                    "cess": e.get("cess", "0.00"),
                    "val": e.get("val", str(Decimal(e.get("txval", "0.00")) + tax)),
                }
            )
        b2b.append({"ctin": ctin, "trdnm": trdnm, "inv": invs})
    return json.dumps(
        {
            "chksum": "x",
            "data": {
                "gstin": gstin,
                "rtnprd": period,
                "version": "1.0",
                "gendt": "14-01-2027",
                "docdata": {"b2b": b2b},
            },
        }
    )


setUpModule = hold_december_2026


class _ReturnRulesCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "return_rules.db"
        self.store = WorkspaceStore(self.db_path)
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.headers = {"X-Lemon-CSRF": token}
        r_prof = self.client.post(
            "/api/v1/workspace/profile",
            headers=self.headers,
            json={
                "brand_name": "Lemon Apparel Studio Pvt. Ltd.",
                "brand_gstin": BRAND_GSTIN,
                "brand_state": "MH",
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
        )
        self.assertEqual(r_prof.status_code, 200, r_prof.text)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    # --- helpers -------------------------------------------------------
    def _saved_credit_checks(self) -> int:
        with closing(sqlite3.connect(str(self.db_path))) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM gstr2b_recon_runs WHERE return_period='122026'"
            ).fetchone()[0]

    def _profile_turnover(self, amount: str) -> None:
        r = self.client.post(
            "/api/v1/workspace/profile",
            headers=self.headers,
            json={
                "brand_name": "Lemon Apparel Studio Pvt. Ltd.",
                "brand_gstin": BRAND_GSTIN,
                "brand_state": "MH",
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": amount,
            },
        )
        self.assertEqual(r.status_code, 200, r.text)

    def _save_sales(
        self,
        shop_rows: list[dict[str, str]],
        *,
        ship_rows: list[dict[str, str]] | None = None,
        rzp_rows: list[dict[str, str]] | None = None,
        period: str = "122026",
        recon_date: str = "2026-12-31",
    ):
        return self.client.post(
            "/api/v1/workspace/sales/save",
            headers=self.headers,
            json={
                "seller_state": "MH",
                "shopify_csv": shopify_csv(shop_rows),
                "shiprocket_csv": shiprocket_csv(ship_rows) if ship_rows else "",
                "razorpay_csv": razorpay_csv(rzp_rows) if rzp_rows else "",
                "recon_date": recon_date,
                "return_period": period,
            },
        )

    def _save_bill(
        self,
        *,
        bill_id: str,
        vendor_name: str,
        vendor_gstin: str,
        invoice_no: str,
        invoice_date: str,
        taxable: str,
        cgst: str = "0.00",
        sgst: str = "0.00",
        igst: str = "0.00",
        total: str | None = None,
        founder_approved: bool = True,
        return_period: str | None = None,
        **extra,
    ):
        draft = {
            "bill_id": bill_id,
            "source": "pdf_digital",
            "vendor_name": vendor_name,
            "vendor_gstin": vendor_gstin,
            "invoice_no": invoice_no,
            "invoice_date": invoice_date,
            "hsn_or_sac": extra.pop("hsn_or_sac", "610910"),
            "description": "Cotton tees",
            "taxable_value": taxable,
            "cgst": cgst,
            "sgst": sgst,
            "igst": igst,
            "total_amount": total
            or str(Decimal(taxable) + Decimal(cgst) + Decimal(sgst) + Decimal(igst)),
            "confidence": "0.98",
            "founder_approved": founder_approved,
        }
        draft.update(extra)
        return self.client.post(
            "/api/v1/workspace/bills/save",
            headers=self.headers,
            json={"draft": draft, "booking_date": invoice_date, "return_period": return_period},
        )

    def _save_gstr2b(self, raw_json: str, *, company_id: str | None = None):
        payload = {
            "brand_state": "MH",
            "brand_gstin": BRAND_GSTIN,
            "gstr2b_json": raw_json,
        }
        if company_id is not None:
            payload["company_id"] = company_id
        return self.client.post(
            "/api/v1/workspace/gstr2b/save", headers=self.headers, json=payload
        )

    def _prepare(self, period: str = "122026", **extra):
        payload = {"as_of_date": extra.pop("as_of_date", "2027-01-05"), **extra}
        return self.client.post(
            f"/api/v1/filing/prepare/{period}", headers=self.headers, json=payload
        )

    def _state(self, *, company_id: str | None = None, return_period: str | None = None):
        params: dict[str, str] = {}
        if company_id is not None:
            params["company_id"] = company_id
        if return_period is not None:
            params["return_period"] = return_period
        return self.client.get("/api/v1/workspace/state", headers=self.headers, params=params)

    def _credit_choice(self, bill_id: str, return_period: str, choice: str, company_id=None):
        payload = {
            "bill_id": bill_id,
            "return_period": return_period,
            "choice": choice,
        }
        if company_id is not None:
            payload["company_id"] = company_id
        return self.client.post(
            "/api/v1/filing/credit-choice", headers=self.headers, json=payload
        )

    def _credit_choices(self, period: str, company_id: str | None = None):
        params = {}
        if company_id is not None:
            params["company_id"] = company_id
        return self.client.get(
            f"/api/v1/filing/credit-choices/{period}", headers=self.headers, params=params
        )

    def _import_marketplace(
        self,
        *,
        channel: str,
        csv_text: str,
        recon_date: str = "2027-01-15",
    ):
        return self.client.post(
            "/api/v1/multichannel/import-csv",
            headers=self.headers,
            json={
                "channel": channel,
                "tax_report_csv": csv_text,
                "brand_name": "Lemon Apparel Studio Pvt. Ltd.",
                "recon_date": recon_date,
            },
        )

    def _clean_order_bundle(self, oid: str = "#9001", total: str = "1050.00", taxes: str = "50.00"):
        return (
            shopify_order(oid, "2026-12-05", total, taxes),
            [shipment(oid, total)],
            [payment(oid, total)],
        )

    def _assert_no_bad_texts(self, body: dict) -> None:
        texts: list[str] = []
        for key in (
            "plain_english_summary",
            "orders_excluded_reasons",
            "excluded_bill_notes",
            "warnings",
            "portal_steps",
            "money_notes",
        ):
            value = body.get(key)
            if isinstance(value, str):
                texts.append(value)
            elif isinstance(value, list):
                texts.extend(str(v) for v in value)
        for ex in body.get("exceptions", []):
            if isinstance(ex, dict):
                texts.append(str(ex.get("narration", "")))
        blob = "\n".join(texts)
        self.assertNotRegex(blob, r"\b(?:0[1-9]|1[0-2])20\d{2}\b")
        self.assertNotIn("_", blob)
        for banned in ("quarantined", "suspense", "fail-closed"):
            self.assertNotIn(banned, blob.lower())


class TestR1MoneyNotes(_ReturnRulesCase):
    def test_01_unsettled_paid_orders_do_not_hold_good_month(self) -> None:
        orders: list[dict[str, str]] = []
        for i in range(4):
            oid = f"#100{i + 1}"
            orders.extend(shopify_order(oid, f"2026-12-0{i + 2}", "1050.00", "50.00"))
        # one clean order with settlement but no courier file (money-only too)
        orders.extend(shopify_order("#1009", "2026-12-08", "1050.00", "50.00"))
        rzp = [payment("#1009", "1050.00")]
        r_sales = self._save_sales(orders, rzp_rows=rzp)
        self.assertEqual(r_sales.status_code, 422, r_sales.text)
        r_prep = self._prepare()
        body = r_prep.json()
        self.assertEqual(body["safe_end_state"], "auto_verified", body)
        self.assertEqual(r_prep.status_code, 200, body)
        notes = "\n".join(body["money_notes"])
        self.assertIn("4 paid orders have not reached your bank yet", notes)
        self.assertIn("This does not change your GST.", notes)
        codes = {e["code"] for e in body["exceptions"]}
        self.assertNotIn("PREPAID_UNSETTLED", codes)
        self.assertNotIn("ORDER_MISSING_SHIPMENT", codes)
        self._assert_no_bad_texts(body)

    def test_02_one_order_without_state_still_needs_review(self) -> None:
        orders: list[dict[str, str]] = []
        orders.extend(shopify_order("#1001", "2026-12-02", "1050.00", "50.00"))
        orders.extend(shopify_order("#1002", "2026-12-03", "1050.00", "50.00"))
        orders.extend(shopify_order("#1003", "2026-12-04", "1050.00", "50.00"))
        orders.extend(shopify_order("#1004", "2026-12-05", "1050.00", "50.00"))
        orders.extend(shopify_order("#1005", "2026-12-06", "1050.00", "50.00", state=""))
        rzp = [payment(f"#100{i}", "1050.00") for i in (1, 2, 3, 4)]
        r_sales = self._save_sales(orders, rzp_rows=rzp)
        self.assertEqual(r_sales.status_code, 422, r_sales.text)
        body = self._prepare().json()
        self.assertEqual(body["safe_end_state"], "needs_review", body)
        reasons = "\n".join(body["orders_excluded_reasons"])
        self.assertIn("1 order has no delivery state (#1005)", reasons)
        self.assertIn("Choose the state in To-Do", reasons)

    def test_03_twelve_orders_without_state_grouped_five_and_more(self) -> None:
        orders: list[dict[str, str]] = []
        for i in range(12):
            orders.extend(
                shopify_order(
                    f"#10{i + 1:02d}",
                    "2026-12-05",
                    "1050.00",
                    "50.00",
                    state="",
                )
            )
        r_sales = self._save_sales(orders)
        self.assertEqual(r_sales.status_code, 422, r_sales.text)
        body = self._prepare().json()
        self.assertEqual(body["safe_end_state"], "needs_review")
        missing_group = [
            r for r in body["orders_excluded_reasons"] if "no delivery state" in r
        ]
        self.assertEqual(len(missing_group), 1, body["orders_excluded_reasons"])
        line = missing_group[0]
        self.assertIn("12 orders have no delivery state", line)
        self.assertEqual(line.count("#"), 5, line)
        self.assertIn("and 7 more", line)
        self.assertEqual(body["open_points"], [])

    def test_04_razorpay_wrong_net_does_not_block_return(self) -> None:
        order = shopify_order("#1001", "2026-12-05", "1050.00", "50.00")
        rzp = [
            payment(
                "#1001",
                "1050.00",
                fee="10.00",
                tax="1.80",
                credit="1050.00",
            )
        ]
        r_sales = self._save_sales(order, rzp_rows=rzp)
        self.assertEqual(r_sales.status_code, 422, r_sales.text)
        r_prep = self._prepare()
        body = r_prep.json()
        self.assertEqual(body["safe_end_state"], "auto_verified", body)
        self.assertEqual(r_prep.status_code, 200, body)
        codes = {e["code"] for e in body["exceptions"]}
        self.assertNotIn("RAZORPAY_SETTLEMENT_MATH_ERROR", codes)
        notes = "\n".join(body["money_notes"])
        self.assertTrue(notes, body["money_notes"])


class TestR2Marketplace(_ReturnRulesCase):
    def test_05_unclear_marketplace_invoice_counted_and_reasoned(self) -> None:
        rows = [
            _amazon_row(
                invoice="BAD-RATE",
                invoice_date="09/12/2026",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="115.00",
                ship_to="KA",
            ),
        ]
        for i in range(4):
            rows.append(
                _amazon_row(
                    invoice=f"GOOD-{i + 1}",
                    invoice_date="09/12/2026",
                    taxable="1000.00",
                    cgst="25.00",
                    sgst="25.00",
                    ship_to="MH",
                )
            )
        r = self._import_marketplace(channel="amazon_in", csv_text=_mkt_csv(AMAZON_MTR_HEADER, rows))
        self.assertEqual(r.status_code, 422, r.text)
        r_prep = self._prepare()
        body = r_prep.json()
        self.assertEqual(body["safe_end_state"], "needs_review", body)
        self.assertEqual(body["orders_total_count"], 5)
        self.assertEqual(body["orders_included_count"], 4)
        self.assertIn("4 of 5", body["plain_english_summary"])
        reasons = "\n".join(body["orders_excluded_reasons"])
        self.assertTrue(reasons)
        self.assertIn("Amazon invoice", reasons)
        self._assert_no_bad_texts(body)

    def test_06_clean_marketplace_month_auto_verified_and_table14_step(self) -> None:
        rows = [
            _amazon_row(
                invoice="IN-MH-101",
                invoice_date="05/12/2026",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
            _amazon_row(
                invoice="IN-KA-102",
                invoice_date="06/12/2026",
                taxable="2000.00",
                cgst="0.00",
                sgst="0.00",
                igst="360.00",
                ship_to="KA",
            ),
            _amazon_row(
                invoice="IN-DL-103",
                invoice_date="07/12/2026",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="30.00",
                ship_to="DL",
            ),
        ]
        r = self._import_marketplace(channel="amazon_in", csv_text=_mkt_csv(AMAZON_MTR_HEADER, rows))
        self.assertIn(r.status_code, (200, 422), r.text)
        r_prep = self._prepare()
        body = r_prep.json()
        self.assertEqual(body["safe_end_state"], "auto_verified", body)
        self.assertEqual(r_prep.status_code, 200, body)
        steps = "\n".join(body["portal_steps"])
        self.assertIn("Amazon sales also belong in Table 14 of GSTR-1", steps)
        self.assertIn("value Rs 4,000.00", steps)
        self.assertIn("IGST Rs 390.00", steps)
        self.assertIn("CGST Rs 25.00", steps)
        self.assertIn("SGST Rs 25.00", steps)
        self.assertIn("One step is left on the GST portal.", body["plain_english_summary"])
        self._assert_no_bad_texts(body)


class TestR3ClearReasons(_ReturnRulesCase):
    def test_07_excluded_bill_note_plain_no_code_no_id(self) -> None:
        clean = self._clean_order_bundle()
        self._save_sales(clean[0], ship_rows=clean[1], rzp_rows=clean[2])
        r_good = self._save_bill(
            bill_id="GOOD-1",
            vendor_name="Good Vendor",
            vendor_gstin=_mk_gstin("27"),
            invoice_no="GV/100",
            invoice_date="2026-12-05",
            taxable="1000.00",
            cgst="50.00",
            sgst="50.00",
            total="1100.00",
        )
        self.assertEqual(r_good.status_code, 200, r_good.text)
        r_bad = self._save_bill(
            bill_id="BAD-ID-77",
            vendor_name="Acme Prints",
            vendor_gstin=_mk_gstin("27", "AABCB9876D"),
            invoice_no="AP-11",
            invoice_date="2026-12-06",
            taxable="1000.00",
            cgst="50.00",
            sgst="50.00",
            total="1180.00",
        )
        self.assertEqual(r_bad.status_code, 422, r_bad.text)
        body = self._prepare().json()
        self.assertEqual(body["safe_end_state"], "needs_review")
        notes = "\n".join(body["excluded_bill_notes"])
        self.assertIn("Acme Prints", notes)
        self.assertIn("AP-11", notes)
        self.assertIn("Rs 1,180.00", notes)
        self.assertIn("Open To-Do to finish it.", notes)
        self.assertNotIn("BILL_ARITHMETIC_MISMATCH", notes)
        self.assertNotIn("BAD-ID-77", notes)
        self.assertNotIn("_", notes)
        self._assert_no_bad_texts(body)

    def test_08_brand_above_5cr_groups_missing_hsn_into_one_exception(self) -> None:
        self._profile_turnover("80000000.00")
        orders: list[dict[str, str]] = []
        ship_rows: list[dict[str, str]] = []
        rzp_rows: list[dict[str, str]] = []
        for i in range(12):
            oid = f"#20{i + 1:02d}"
            orders.extend(shopify_order(oid, "2026-12-05", "1050.00", "50.00"))
            ship_rows.append(shipment(oid, "1050.00"))
            rzp_rows.append(payment(oid, "1050.00"))
        self._save_sales(orders, ship_rows=ship_rows, rzp_rows=rzp_rows)
        body = self._prepare().json()
        self.assertEqual(body["safe_end_state"], "hard_integrity_block", body)
        hsn_exs = [
            e for e in body["exceptions"] if e["code"] == "TABLE12_OUTWARD_HSN_INVALID"
        ]
        self.assertEqual(len(hsn_exs), 1, [e["code"] for e in body["exceptions"]])
        ex = hsn_exs[0]
        self.assertEqual(ex["metadata"]["documents"], 12)
        self.assertEqual(ex["metadata"]["min_digits"], 6)
        self.assertEqual(ex["metadata"]["hsn_code"], "")
        self.assertIn("12 invoices have products without a tax code (HSN)", ex["narration"])
        self.assertIn("Add the codes in To-Do.", ex["narration"])

    def test_08b_short_hsn_code_groups_wording(self) -> None:
        from src.engine.gsp_bridge import prepare_gsp_filing_bundle
        from src.schema import GSPAuthMode, GSPFilingPrepareRequest, GSPOutwardSupplyLine, EntityType
        res = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin=BRAND_GSTIN,
                brand_name="Large Brand",
                entity_type=EntityType.PROPRIETORSHIP,
                return_period="122026",
                as_of_date=date(2027, 1, 5),
                aato_inr=Decimal("80000000.00"),
                auth_mode=GSPAuthMode.EVC_OTP,
                outward_lines=[
                    GSPOutwardSupplyLine(
                        doc_no="S-1",
                        doc_date=date(2026, 12, 5),
                        supply_kind="b2c",
                        recipient_gstin="",
                        place_of_supply="27",
                        hsn_code="6109",
                        uqc="PCS",
                        quantity=Decimal("1"),
                        taxable_value=Decimal("1000.00"),
                        cgst=Decimal("25.00"),
                        sgst=Decimal("25.00"),
                        igst=Decimal("0.00"),
                        cess=Decimal("0.00"),
                    )
                ],
            )
        )
        hsn_exs = [
            e for e in res.exceptions if e.code == "TABLE12_OUTWARD_HSN_INVALID"
        ]
        self.assertTrue(hsn_exs, res.exceptions)
        self.assertIn("short code 6109", hsn_exs[0].narration)

    def test_09_one_invalid_buyer_gstin_order_with_three_lines_one_exception(self) -> None:
        buyer_bad = _mk_gstin("29")[:14] + "9"
        # make sure it's invalid
        self.assertFalse(validate_gstin(buyer_bad).valid)
        rows = shopify_order(
            "#1006",
            "2026-12-05",
            "3150.00",
            "150.00",
            Notes=f"GSTIN: {buyer_bad}",
            lines=[
                ("Cotton Tee", "1050.00", "TEE-1", 1),
                ("Cotton Tee 2", "1050.00", "TEE-2", 1),
                ("Cotton Tee 3", "1050.00", "TEE-3", 1),
            ],
        )
        r_sales = self._save_sales(
            rows,
            ship_rows=[shipment("#1006", "3150.00")],
            rzp_rows=[payment("#1006", "3150.00")],
        )
        self.assertIn(r_sales.status_code, (200, 422), r_sales.text)
        body = self._prepare().json()
        exs = [
            e for e in body["exceptions"] if e["code"] == "INVALID_BUYER_GSTIN_TREATED_B2CS"
        ]
        self.assertEqual(len(exs), 1, exs)
        ex = exs[0]
        self.assertEqual(ex["metadata"]["order_id"], "1006")
        self.assertIn("Order 1006: the customer's GST number", ex["narration"])
        self.assertIn(buyer_bad, ex["narration"])
        self.assertIn("The sale is filed as a sale to a normal customer.", ex["narration"])
        self.assertIn("Correct the number in To-Do, or say that the customer has none.", ex["narration"])
        # The page shows this point with the order number; nothing is named twice.
        self.assertEqual(body["open_points"], [ex["narration"]])

    def test_15_plain_text_scan_for_old_summary_keys(self) -> None:
        # exercise old summary strings through empty-month and missing-2B paths
        r_empty = self._prepare("112026")
        self.assertEqual(r_empty.status_code, 422)
        self._assert_no_bad_texts(r_empty.json())
        order, ship_rows, rzp_rows = self._clean_order_bundle()
        self._save_sales(order, ship_rows=ship_rows, rzp_rows=rzp_rows)
        self._save_bill(
            bill_id="B-1",
            vendor_name="Good Vendor",
            vendor_gstin=_mk_gstin("27"),
            invoice_no="GV/1",
            invoice_date="2026-12-05",
            taxable="1000.00",
            cgst="50.00",
            sgst="50.00",
            total="1100.00",
        )
        body = self._prepare().json()
        self.assertIn("December 2026", body["plain_english_summary"])
        self._assert_no_bad_texts(body)
        self.assertNotIn("ims_records", UnifiedFilingPrepareRequest.model_fields)


class TestR4ImportOfServicesRow4a2(_ReturnRulesCase):
    def test_10_foreign_services_go_to_imgs_and_domestic_rcm_to_isrc(self) -> None:
        r_foreign = self._save_bill(
            bill_id="FOREIGN-1",
            vendor_name="OpenAI LLC",
            vendor_gstin="",
            invoice_no="OAI-1",
            invoice_date="2026-12-05",
            taxable="3900.00",
            igst="0.00",
            total="3900.00",
            rcm_choice="import_of_services",
        )
        self.assertIn(r_foreign.status_code, (200, 422), r_foreign.text)
        self.assertEqual(r_foreign.json()["bill"]["is_rcm"], True)
        r_landlord = self._save_bill(
            bill_id="RENT-1",
            vendor_name="Suresh Patil (landlord)",
            vendor_gstin="",
            invoice_no="RENT/1",
            invoice_date="2026-12-05",
            taxable="60000.00",
            hsn_or_sac="997212",
            total="60000.00",
        )
        self.assertIn(r_landlord.status_code, (200, 422), r_landlord.text)
        self.assertEqual(r_landlord.json()["bill"]["rcm_kind"], "commercial_rent")
        r_prep = self._prepare(nil_return_confirmed=True)
        body = r_prep.json()
        self.assertNotEqual(body["safe_end_state"], "hard_integrity_block", body)
        gstr3b = body["gstr3b_payload"]
        itc_avl = {row["ty"]: row for row in gstr3b["itc_elg"]["itc_avl"]}
        self.assertEqual(itc_avl["IMPS"]["iamt"], "702.00")
        self.assertEqual(itc_avl["ISRC"]["igst"] if "igst" in itc_avl["ISRC"] else itc_avl["ISRC"]["iamt"], "0.00")
        self.assertEqual(itc_avl["ISRC"]["camt"], "5400.00")
        self.assertEqual(itc_avl["ISRC"]["samt"], "5400.00")
        isup = gstr3b["sup_details"]["isup_rev"]
        self.assertEqual(isup["iamt"], "702.00")
        self.assertEqual(isup["camt"], "5400.00")
        self.assertEqual(isup["samt"], "5400.00")
        util = body["result"]["gstr3b_utilization"]
        self.assertEqual(util["table_4a2_import_services_itc"], "702.00")
        self.assertEqual(util["table_4a3_rcm_itc"], "10800.00")
        self.assertEqual(util["cash_payable_rcm_igst"], "11502.00")
        self.assertEqual(util["total_cash_payable"], "11502.00")
        self.assertEqual(body["rcm_igst"], "702.00")

    def test_11_old_saved_gstr2b_run_without_new_field_loads_and_sums(self) -> None:
        old_recon = {
            "safe_end_state": "auto_verified",
            "recipient_gstin": BRAND_GSTIN,
            "return_period": "122026",
            "safe_claimable_itc_table_4a5": "100.00",
            "rcm_itc_table_4a3": "50.00",
            "items": [],
            "exceptions": [],
        }
        with closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.execute(
                """
                INSERT INTO gstr2b_recon_runs (
                    run_id, company_id, return_period, recipient_gstin, safe_end_state,
                    safe_claimable_itc, at_risk_itc, gstr2b_json, recon_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "OLD-RUN",
                    "default",
                    "122026",
                    BRAND_GSTIN,
                    "auto_verified",
                    "100.00",
                    "0.00",
                    _gstr2b_json([]),
                    json.dumps(old_recon),
                    "2026-12-14T00:00:00+00:00",
                ),
            )
            conn.commit()
        saved = self.store.get_latest_gstr2b_run(return_period="122026")
        self.assertIsNotNone(saved)
        recon = saved[0]
        self.assertEqual(recon.rcm_itc_table_4a3, Decimal("50.00"))
        self.assertEqual(recon.rcm_itc_table_4a2, ZERO)
        self.assertEqual(recon.bills_signature, "")
        summary = export_gstr3b_ca_summary_json(recon, brand_gstin=BRAND_GSTIN)
        tables = summary["gstr3b_tables"]
        self.assertEqual(tables["table_4_a_3_inward_rcm_itc"], "50.00")
        self.assertEqual(tables["table_4_a_2_import_of_services_itc"], "0.00")
        self.assertEqual(tables["table_3_1_d_inward_rcm_igst_liability"], "50.00")


class TestR5CreditChoicesAndR6LateBills(_ReturnRulesCase):
    def _save_dec_bills_and_2b(self):
        gstin_a = _mk_gstin("27", "AABCA1111A")
        gstin_b = _mk_gstin("27", "AABCB2222B")
        r1 = self._save_bill(
            bill_id="DEC-1000",
            vendor_name="Cotton Mill",
            vendor_gstin=gstin_a,
            invoice_no="CM-7",
            invoice_date="2026-12-05",
            taxable="20000.00",
            cgst="500.00",
            sgst="500.00",
            total="21000.00",
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        r2 = self._save_bill(
            bill_id="DEC-2000",
            vendor_name="Loom Works",
            vendor_gstin=gstin_b,
            invoice_no="LW-8",
            invoice_date="2026-12-06",
            taxable="40000.00",
            cgst="1000.00",
            sgst="1000.00",
            total="42000.00",
        )
        self.assertEqual(r2.status_code, 200, r2.text)
        raw_2b = _gstr2b_json(
            [
                {
                    "ctin": gstin_a,
                    "trdnm": "Cotton Mill",
                    "inum": "CM-7",
                    "dt": "05-12-2026",
                    "txval": "20000.00",
                    "cgst": "500.00",
                    "sgst": "500.00",
                },
                {
                    "ctin": gstin_b,
                    "trdnm": "Loom Works",
                    "inum": "LW-8",
                    "dt": "06-12-2026",
                    "txval": "40000.00",
                    "cgst": "1000.00",
                    "sgst": "1000.00",
                },
            ]
        )
        return raw_2b

    def test_12_14_late_bill_confirm_claim_already_claimed_flow(self) -> None:
        gstin = _mk_gstin("27", "AABCL5555L")
        r_bill = self._save_bill(
            bill_id="OCT-LF-55",
            vendor_name="Late Filer Pvt Ltd",
            vendor_gstin=gstin,
            invoice_no="LF/55",
            invoice_date="2026-10-20",
            taxable="100000.00",
            cgst="2500.00",
            sgst="2500.00",
            total="105000.00",
        )
        self.assertEqual(r_bill.status_code, 200, r_bill.text)
        raw_2b = _gstr2b_json(
            [
                {
                    "ctin": gstin,
                    "trdnm": "Late Filer Pvt Ltd",
                    "inum": "LF/55",
                    "dt": "20-10-2026",
                    "txval": "100000.00",
                    "cgst": "2500.00",
                    "sgst": "2500.00",
                }
            ]
        )
        r_2b = self._save_gstr2b(raw_2b)
        self.assertIn(r_2b.status_code, (200, 422), r_2b.text)
        recon = r_2b.json()["recon"]
        self.assertEqual(recon["safe_claimable_itc_table_4a5"], "5000.00")
        self.assertIn("LATE_SUPPLIER_CREDIT_CONFIRM", {e["code"] for e in recon["exceptions"]})
        state = self._state(return_period="122026").json()
        snap = state["latest_gstr2b_recon"]
        self.assertEqual(snap["safe_claimable_itc_table_4a5"], "5000.00")
        self.assertEqual(len(snap["late_bills"]), 1)
        self.assertEqual(snap["late_bills"][0]["bill_id"], "OCT-LF-55")
        body = self._prepare().json()
        self.assertIn("LATE_SUPPLIER_CREDIT_CONFIRM", {e["code"] for e in body["exceptions"]})
        self.assertEqual(body["gstr3b_payload"]["itc_elg"]["itc_avl"][4]["ty"], "OTH")
        self.assertEqual(body["gstr3b_payload"]["itc_elg"]["itc_avl"][4]["camt"], "2500.00")
        self.assertEqual(len(body["open_points"]), 1, body["open_points"])
        self.assertIn("Confirm that you have not claimed it before", body["open_points"][0])

        # claim
        r_claim = self._credit_choice("OCT-LF-55", "122026", "claim")
        self.assertEqual(r_claim.status_code, 200, r_claim.text)
        state2 = self._state(return_period="122026").json()
        snap2 = state2["latest_gstr2b_recon"]
        self.assertEqual(snap2["safe_claimable_itc_table_4a5"], "5000.00")
        self.assertEqual(snap2["late_bills"], [])
        body2 = self._prepare().json()
        self.assertNotIn("LATE_SUPPLIER_CREDIT_CONFIRM", {e["code"] for e in body2["exceptions"]})
        self.assertEqual(body2["result"]["gstr3b_utilization"]["table_4a5_eligible_itc"], "5000.00")

        # already_claimed
        r_already = self._credit_choice("OCT-LF-55", "122026", "already_claimed")
        self.assertEqual(r_already.status_code, 200, r_already.text)
        state3 = self._state(return_period="122026").json()
        snap3 = state3["latest_gstr2b_recon"]
        self.assertEqual(snap3["safe_claimable_itc_table_4a5"], "0.00")
        self.assertEqual(snap3["unbooked_only_in_2b_itc"], "0.00")
        codes3 = {e["code"] for e in snap3.get("exceptions", [])}
        self.assertNotIn("ITC_MISSING_IN_GSTR2B", codes3)
        self.assertNotIn("INVOICE_ONLY_IN_GSTR2B", codes3)
        body3 = self._prepare().json()
        self.assertEqual(body3["result"]["gstr3b_utilization"]["table_4a5_eligible_itc"], "0.00")
        warnings = "\n".join(body3["warnings"])
        self.assertIn("Rs 5,000.00 GST from Late Filer Pvt Ltd, invoice LF/55, is left out", warnings)
        self.assertIn("you claimed it in an earlier return.", warnings)
        codes3b = {e["code"] for e in body3["exceptions"]}
        self.assertNotIn("ITC_MISSING_IN_GSTR2B", codes3b)
        self.assertNotIn("INVOICE_ONLY_IN_GSTR2B", codes3b)

    def test_14a_no_gstr2b_claim_is_zero_regardless_of_choice(self) -> None:
        gstin_nov = _mk_gstin("27", "AABCN3333N")
        gstin_d1 = _mk_gstin("27", "AABCD4444D")
        gstin_d2 = _mk_gstin("27", "AABCE5555E")
        for bid, vname, vg, inv, dt, tx, c, s in (
            ("NOV-5000", "Nov Vendor", gstin_nov, "NV/1", "2026-11-10", "100000.00", "2500.00", "2500.00"),
            ("DEC-1000", "Cotton Mill", gstin_d1, "CM-7", "2026-12-05", "20000.00", "500.00", "500.00"),
            ("DEC-2000", "Loom Works", gstin_d2, "LW-8", "2026-12-06", "40000.00", "1000.00", "1000.00"),
        ):
            r = self._save_bill(
                bill_id=bid,
                vendor_name=vname,
                vendor_gstin=vg,
                invoice_no=inv,
                invoice_date=dt,
                taxable=tx,
                cgst=c,
                sgst=s,
            )
            self.assertEqual(r.status_code, 200, r.text)
        r_hold = self._credit_choice("DEC-1000", "122026", "hold")
        self.assertEqual(r_hold.status_code, 200, r_hold.text)
        body = self._prepare().json()
        util = body["result"]["gstr3b_utilization"]
        self.assertEqual(util["table_4a5_eligible_itc"], "0.00")
        self.assertEqual(
            body["gstr3b_payload"]["itc_elg"]["itc_avl"][4]["ty"], "OTH"
        )
        self.assertEqual(body["gstr3b_payload"]["itc_elg"]["itc_avl"][4]["camt"], "0.00")

    def test_14b_14c_hold_then_remove_choice_and_ca_pack_agrees(self) -> None:
        raw_2b = self._save_dec_bills_and_2b()
        r_hold = self._credit_choice("DEC-1000", "122026", "hold")
        self.assertEqual(r_hold.status_code, 200, r_hold.text)
        r_2b = self._save_gstr2b(raw_2b)
        self.assertIn(r_2b.status_code, (200, 422), r_2b.text)
        self.assertEqual(r_2b.json()["recon"]["safe_claimable_itc_table_4a5"], "2000.00")
        body = self._prepare().json()
        self.assertEqual(body["result"]["gstr3b_utilization"]["table_4a5_eligible_itc"], "2000.00")
        warnings = "\n".join(body["warnings"])
        self.assertIn("you put it on hold.", warnings)

        # CA audit pack agrees
        pack_resp = self.client.get(
            "/api/v1/export/ca-audit-pack/122026",
            headers=self.headers,
            params={"as_of_date": "2027-01-05", "format": "json"},
        )
        self.assertEqual(pack_resp.status_code, 200, pack_resp.text)
        zip_bytes = base64.b64decode(pack_resp.json()["zip_base64"])
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            gstr3b_summary = json.loads(
                zf.read("01_gst_filing/gstr3b_summary_122026.json").decode("utf-8")
            )
            recon_csv = zf.read("01_gst_filing/gstr2b_recon_122026.csv").decode("utf-8")
        tables = gstr3b_summary["gstr2b_itc_summary"]["gstr3b_tables"]
        self.assertEqual(tables["table_4_a_5_all_other_safe_itc"], "2000.00")
        self.assertIn("2000.00", recon_csv)
        self.assertNotIn("1000.00", recon_csv)

        # remove choice -> 3000
        r_clear = self._credit_choice("DEC-1000", "122026", "")
        self.assertEqual(r_clear.status_code, 200, r_clear.text)
        state = self._state(return_period="122026").json()
        self.assertEqual(
            state["latest_gstr2b_recon"]["safe_claimable_itc_table_4a5"], "3000.00"
        )
        body2 = self._prepare().json()
        self.assertEqual(body2["result"]["gstr3b_utilization"]["table_4a5_eligible_itc"], "3000.00")

    def test_14d_credit_choice_validation_errors(self) -> None:
        gstin = _mk_gstin("27", "AABCV6666V")
        r = self._save_bill(
            bill_id="B-1",
            vendor_name="Vendor One",
            vendor_gstin=gstin,
            invoice_no="V/1",
            invoice_date="2026-12-05",
            taxable="1000.00",
            cgst="50.00",
            sgst="50.00",
        )
        self.assertEqual(r.status_code, 200, r.text)
        r_rcm = self._save_bill(
            bill_id="R-1",
            vendor_name="Suresh Patil (landlord)",
            vendor_gstin="",
            invoice_no="R/1",
            invoice_date="2026-12-05",
            taxable="60000.00",
            hsn_or_sac="997212",
            total="60000.00",
        )
        self.assertIn(r_rcm.status_code, (200, 422), r_rcm.text)
        self.assertEqual(self._credit_choice("R-1", "122026", "hold").status_code, 422)
        self.assertEqual(self._credit_choice("NOPE", "122026", "hold").status_code, 404)
        self.assertEqual(self._credit_choice("B-1", "13", "hold").status_code, 422)
        self.assertEqual(self._credit_choice("B-1", "122026", "maybe").status_code, 422)

    def test_14e_editing_bill_keeps_credit_choice(self) -> None:
        gstin = _mk_gstin("27", "AABCW7777W")
        r = self._save_bill(
            bill_id="B-EDIT",
            vendor_name="Edit Vendor",
            vendor_gstin=gstin,
            invoice_no="EV/1",
            invoice_date="2026-12-05",
            taxable="1000.00",
            cgst="50.00",
            sgst="50.00",
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self._credit_choice("B-EDIT", "122026", "hold").status_code, 200)
        r_edit = self.client.post(
            "/api/v1/workspace/bills/B-EDIT/approve",
            headers=self.headers,
            json={"description": "Edited description", "founder_approved": True},
        )
        self.assertIn(r_edit.status_code, (200, 422), r_edit.text)
        choices = self._credit_choices("122026").json()
        bills = {b["bill_id"]: b for b in choices["bills"]}
        self.assertEqual(bills["B-EDIT"]["choice"], "hold")

    def test_14f_14g_refresh_gstr2b_check_after_bill_add_delete(self) -> None:
        gstin = _mk_gstin("27", "AABCX8888X")
        raw_2b = _gstr2b_json(
            [
                {
                    "ctin": gstin,
                    "trdnm": "Cotton Mill",
                    "inum": "CM-7",
                    "dt": "05-12-2026",
                    "txval": "20000.00",
                    "cgst": "500.00",
                    "sgst": "500.00",
                }
            ]
        )
        r_2b = self._save_gstr2b(raw_2b)
        self.assertIn(r_2b.status_code, (200, 422), r_2b.text)
        self.assertEqual(r_2b.json()["recon"]["unbooked_only_in_2b_itc"], "1000.00")
        runs_before = self._saved_credit_checks()
        self._save_bill(
            bill_id="ADD-LATER",
            vendor_name="Cotton Mill",
            vendor_gstin=gstin,
            invoice_no="CM-7",
            invoice_date="2026-12-05",
            taxable="20000.00",
            cgst="500.00",
            sgst="500.00",
            total="21000.00",
        )
        state = self._state(return_period="122026").json()
        snap = state["latest_gstr2b_recon"]
        self.assertEqual(snap["safe_claimable_itc_table_4a5"], "1000.00")
        self.assertEqual(snap["unbooked_only_in_2b_itc"], "0.00")
        runs_after = self._saved_credit_checks()
        # The same saved file is checked again; it is not stored a second time.
        self.assertEqual(runs_after, runs_before)

        r_del = self.client.delete(
            "/api/v1/workspace/bills/ADD-LATER", headers=self.headers
        )
        self.assertIn(r_del.status_code, (200, 404), r_del.text)
        state2 = self._state(return_period="122026").json()
        self.assertEqual(state2["latest_gstr2b_recon"]["unbooked_only_in_2b_itc"], "1000.00")
        runs_after_delete = self._saved_credit_checks()
        self._state(return_period="122026")
        runs_after_read2 = self._saved_credit_checks()
        self.assertEqual(runs_after_read2, runs_after_delete)

    def _late_october_bill_in_december_file(self) -> str:
        gstin = _mk_gstin("27", "AABCX8888X")
        saved = self._save_gstr2b(
            _gstr2b_json(
                [
                    {
                        "ctin": gstin,
                        "trdnm": "Cotton Mill",
                        "inum": "CM-7",
                        "dt": "05-10-2026",
                        "txval": "20000.00",
                        "cgst": "500.00",
                        "sgst": "500.00",
                    }
                ]
            )
        )
        self.assertIn(saved.status_code, (200, 422), saved.text)
        return gstin

    def _save_october_bill(self, gstin: str) -> None:
        bill = self._save_bill(
            bill_id="OCT-1",
            vendor_name="Cotton Mill",
            vendor_gstin=gstin,
            invoice_no="CM-7",
            invoice_date="2026-10-05",
            taxable="20000.00",
            cgst="500.00",
            sgst="500.00",
            total="21000.00",
        )
        self.assertEqual(bill.status_code, 200, bill.text)

    def _december_check(self) -> dict[str, str]:
        return dict(self._state(return_period="122026").json()["latest_gstr2b_recon"])

    def test_14m_bill_of_an_older_month_refreshes_the_check_of_this_month(self) -> None:
        gstin = self._late_october_bill_in_december_file()
        self.assertEqual(self._december_check()["unbooked_only_in_2b_itc"], "1000.00")
        self._save_october_bill(gstin)
        self.assertEqual(self._december_check()["unbooked_only_in_2b_itc"], "0.00")
        self.assertEqual(self._december_check()["safe_claimable_itc_table_4a5"], "1000.00")

    def test_14n_check_saved_by_an_older_lemon_is_refreshed_too(self) -> None:
        gstin = self._late_october_bill_in_december_file()
        with self.store._db._write_tx() as conn:
            row = conn.execute("SELECT run_id, recon_json FROM gstr2b_recon_runs").fetchone()
            old = json.loads(row["recon_json"])
            del old["bills_signature"]
            conn.execute(
                "UPDATE gstr2b_recon_runs SET recon_json = ? WHERE run_id = ?",
                (json.dumps(old), row["run_id"]),
            )
        self._save_october_bill(gstin)
        self.assertEqual(self._december_check()["safe_claimable_itc_table_4a5"], "1000.00")

    def test_14o_check_still_refreshes_after_the_profile_was_saved(self) -> None:
        gstin = self._late_october_bill_in_december_file()
        profile = self._state().json()["brand_profile"]
        saved = self.client.post(
            "/api/v1/workspace/profile", headers=self.headers, json={**profile, "brand_name": "New"}
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self._save_october_bill(gstin)
        self.assertEqual(self._december_check()["safe_claimable_itc_table_4a5"], "1000.00")

    def test_14p_unusable_credit_file_never_replaces_the_good_one(self) -> None:
        self.assertEqual(self._save_gstr2b(self._save_dec_bills_and_2b()).status_code, 200)
        good = self._december_check()
        self.assertEqual(good["safe_claimable_itc_table_4a5"], "3000.00")
        row = {
            "ctin": _mk_gstin("27", "AABCA1111A"),
            "trdnm": "Cotton Mill",
            "inum": "CM-7",
            "dt": "05-12-2026",
            "txval": "20000.00",
            "cgst": "500.00",
            "sgst": "500.00",
        }
        raw = _gstr2b_json([row])
        other_number = _mk_gstin("29", "AABCZ9999Z")
        for bad, expected in (
            (raw.replace(BRAND_GSTIN, other_number), f"belongs to GST number {other_number}"),
            (raw[:200], "Lemon cannot use this GST credit file"),
            ('{"hello": 1}', "Lemon cannot use this GST credit file"),
            (raw.replace('"122026"', '""'), "does not say its month"),
        ):
            with self.subTest(expected=expected):
                saved = self._save_gstr2b(bad)
                self.assertEqual(saved.status_code, 422)
                self.assertIn(expected, saved.json()["error"])
                self.assertEqual(self._december_check(), good)

    def test_14q_credit_list_says_why_a_bill_has_no_choice(self) -> None:
        gstin = _mk_gstin("27", "AABCD4444D")
        common = {"vendor_gstin": gstin, "invoice_date": "2026-12-05"}
        self._save_bill(
            bill_id="WRONG-SUM",
            vendor_name="Printer",
            invoice_no="P-1",
            taxable="1000.00",
            cgst="25.00",
            sgst="25.00",
            total="1500.00",
            **common,
        )
        self._save_bill(
            bill_id="GOOD",
            vendor_name="Printer",
            invoice_no="P-2",
            taxable="1000.00",
            cgst="25.00",
            sgst="25.00",
            total="1050.00",
            **common,
        )
        bills = {b["bill_id"]: b for b in self._credit_choices("122026").json()["bills"]}
        self.assertEqual((bills["WRONG-SUM"]["needs_fix"], bills["WRONG-SUM"]["blocked"]), (True, False))
        self.assertEqual((bills["GOOD"]["needs_fix"], bills["GOOD"]["blocked"]), (False, False))

    def test_14h_two_companies_choices_and_refresh_isolated(self) -> None:
        r_comp = self.client.post(
            "/api/v1/workspace/companies",
            headers=self.headers,
            json={
                "company_id": "co-b",
                "brand_name": "Second Brand",
                "gstin": _mk_gstin("29"),
                "state_code": "KA",
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
        )
        self.assertIn(r_comp.status_code, (200, 422), r_comp.text)
        gstin = _mk_gstin("27", "AABCY9999Y")
        # save bill in default company
        r = self._save_bill(
            bill_id="CO-A-BILL",
            vendor_name="Cotton Mill",
            vendor_gstin=gstin,
            invoice_no="CM-7",
            invoice_date="2026-12-05",
            taxable="20000.00",
            cgst="500.00",
            sgst="500.00",
        )
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(
            self._credit_choice("CO-A-BILL", "122026", "hold", company_id="default").status_code,
            200,
        )
        self.assertEqual(
            self._credit_choices("122026", company_id="co-b").json()["bills"], []
        )
        self.assertEqual(
            self._credit_choices("122026", company_id="default").json()["bills"][0]["choice"],
            "hold",
        )
        r_wrong = self._credit_choice("CO-A-BILL", "122026", "claim", company_id="co-b")
        self.assertEqual(r_wrong.status_code, 404)


class TestR8NegativeLiability(_ReturnRulesCase):
    def test_14i_january_only_return_of_dec_kerala_order_is_auto_verified(self) -> None:
        rows = [
            _amazon_row(
                invoice="RET-KL-1",
                invoice_date="20/12/2026",
                txn="Refund",
                order_id="ORD-KL-1",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="50.00",
                ship_to="KL",
                credit_note_no="CN-KL-1",
                credit_note_date="05/01/2027",
            )
        ]
        r = self._import_marketplace(
            channel="amazon_in",
            csv_text=_mkt_csv(AMAZON_MTR_HEADER, rows),
            recon_date="2027-01-15",
        )
        self.assertIn(r.status_code, (200, 422), r.text)
        r_prep = self._prepare("012027", as_of_date="2027-02-05")
        body = r_prep.json()
        self.assertEqual(body["safe_end_state"], "auto_verified", body)
        self.assertEqual(r_prep.status_code, 200, body)
        self.assertTrue(body["gstr1_valid"], body["schema_validation"])
        self.assertTrue(body["gstr3b_valid"], body["schema_validation"])
        osup = body["gstr3b_payload"]["sup_details"]["osup_det"]
        self.assertEqual(osup["txval"], "-1000.00")
        self.assertEqual(osup["iamt"], "-50.00")
        self.assertEqual(body["gstr3b_payload"]["inter_sup"]["unreg_details"], [])
        util = body["result"]["gstr3b_utilization"]
        self.assertEqual(util["total_cash_payable"], "0.00")
        self.assertEqual(body["result"]["negative_liability_igst"], "50.00")
        steps = "\n".join(body["portal_steps"])
        self.assertIn("You had more returns than sales this month.", steps)
        self.assertIn("Rs 50.00 IGST", steps)
        self._assert_no_bad_texts(body)

    def test_14j_inter_state_sales_and_kerala_return_keep_only_positive_state(self) -> None:
        rows = [
            _amazon_row(
                invoice="IN-KA-1",
                invoice_date="05/12/2026",
                taxable="2000.00",
                cgst="0.00",
                sgst="0.00",
                igst="100.00",
                ship_to="KA",
            ),
            _amazon_row(
                invoice="RET-KL-1",
                invoice_date="20/12/2026",
                txn="Refund",
                order_id="ORD-KL-1",
                taxable="700.00",
                cgst="0.00",
                sgst="0.00",
                igst="35.00",
                ship_to="KL",
                credit_note_no="CN-KL-1",
                credit_note_date="20/12/2026",
            ),
            _amazon_row(
                invoice="IN-MH-1",
                invoice_date="06/12/2026",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
        ]
        r = self._import_marketplace(
            channel="amazon_in", csv_text=_mkt_csv(AMAZON_MTR_HEADER, rows)
        )
        self.assertIn(r.status_code, (200, 422), r.text)
        r_prep = self._prepare()
        body = r_prep.json()
        self.assertEqual(body["safe_end_state"], "auto_verified", body)
        self.assertTrue(body["gstr3b_valid"], body["schema_validation"])
        osup = body["gstr3b_payload"]["sup_details"]["osup_det"]
        self.assertEqual(osup["iamt"], "65.00")
        details = body["gstr3b_payload"]["inter_sup"]["unreg_details"]
        self.assertEqual(len(details), 1)
        self.assertEqual(details[0]["pos"], "29")
        self.assertEqual(details[0]["txval"], "2000.00")
        self.assertEqual(details[0]["iamt"], "100.00")
        util = body["result"]["gstr3b_utilization"]
        self.assertEqual(util["total_cash_payable"], "115.00")
        self.assertFalse(
            any("more returns than sales" in step for step in body["portal_steps"])
        )

    def test_14k_own_state_cgst_sgst_negative_never_set_off_against_igst(self) -> None:
        rows = [
            _amazon_row(
                invoice="IN-KA-1",
                invoice_date="05/12/2026",
                taxable="4000.00",
                cgst="0.00",
                sgst="0.00",
                igst="200.00",
                ship_to="KA",
            ),
            _amazon_row(
                invoice="RET-MH-1",
                invoice_date="20/12/2026",
                txn="Refund",
                order_id="ORD-MH-1",
                taxable="400.00",
                cgst="10.00",
                sgst="10.00",
                igst="0.00",
                ship_to="MH",
                credit_note_no="CN-MH-1",
                credit_note_date="20/12/2026",
            ),
        ]
        r = self._import_marketplace(
            channel="amazon_in", csv_text=_mkt_csv(AMAZON_MTR_HEADER, rows)
        )
        self.assertIn(r.status_code, (200, 422), r.text)
        r_prep = self._prepare()
        body = r_prep.json()
        self.assertEqual(body["safe_end_state"], "auto_verified", body)
        self.assertTrue(body["gstr3b_valid"], body["schema_validation"])
        util = body["result"]["gstr3b_utilization"]
        self.assertEqual(util["total_cash_payable"], "200.00")
        self.assertEqual(body["result"]["negative_liability_cgst"], "10.00")
        self.assertEqual(body["result"]["negative_liability_sgst"], "10.00")
        self.assertEqual(util["cash_payable_cgst"], "0.00")
        self.assertEqual(util["cash_payable_sgst"], "0.00")
        self.assertEqual(util["cash_payable_igst"], "200.00")

    def test_14l_legacy_marketplace_and_invalid_buyer_both_reasoned(self) -> None:
        # legacy amazon run with old summary shape (no gst_problems)
        legacy_line = {
            "doc_no": "OLD-AMZ-1",
            "invoice_number": "OLD-AMZ-1",
            "supply_kind": "b2c",
            "recipient_gstin": "",
            "place_of_supply": "27",
            "hsn_code": "61091000",
            "taxable_value": "1000.00",
            "cgst": "25.00",
            "sgst": "25.00",
            "igst": "0.00",
            "doc_date": "2026-12-01",
            "uqc": "PCS",
            "quantity": "1",
            "gst_rate_pct": "5",
            "cess": "0.00",
            "orig_doc_no": "",
            "cdnur_typ": "",
            "inv_typ": "R",
            "reverse_charge": False,
        }
        with closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.execute(
                "INSERT INTO marketplace_sales_runs "
                "(run_id, company_id, return_period, channel, summary_json, outward_lines_json, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "OLD-AMZ-RUN",
                    "default",
                    "122026",
                    "amazon_in",
                    json.dumps({"safe_end_state": "auto_verified", "return_period": "122026"}),
                    json.dumps([legacy_line]),
                    "2026-12-01T00:00:00+00:00",
                ),
            )
            conn.commit()
        fk_rows = [
            _flipkart_row(
                invoice="BAD-GST-1",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="180.00",
                ship_to="KA",
                buyer_gstin="29ABC",
            )
        ]
        r = self._import_marketplace(
            channel="flipkart", csv_text=_mkt_csv(FLIPKART_HEADER, fk_rows)
        )
        self.assertEqual(r.status_code, 422, r.text)
        r_prep = self._prepare()
        body = r_prep.json()
        self.assertEqual(body["safe_end_state"], "needs_review", body)
        self.assertEqual(body["orders_total_count"], 2)
        self.assertEqual(body["orders_included_count"], 2)
        reasons = "\n".join(body["orders_excluded_reasons"])
        self.assertIn("Oops", reasons) if False else None
        self.assertTrue("older" in reasons.lower() or "upload" in reasons.lower(), reasons)
        self.assertIn("customer GST number", reasons)
        codes = {e["code"] for e in body["exceptions"]}
        self.assertIn("MARKETPLACE_UPLOAD_AGAIN", codes)
        self.assertIn("MARKETPLACE_BUYER_GSTIN_INVALID", codes)


if __name__ == "__main__":
    unittest.main()
