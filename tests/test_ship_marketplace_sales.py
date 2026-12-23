"""Sprint MKT-Sales tests: marketplace tax-report rows -> GST lines, month handling, merge/status/delete."""

from __future__ import annotations

import csv
import io
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.gst import validate_gstin
from src.schema import MarketplaceCSVImportRequest, SalesChannel

BRAND_GSTIN = "27AABCL1234C1Z4"
OTHER_GSTIN = "29AABCL1234C1Z0"

AMAZON_MTR_HEADER = [
    "Seller Gstin",
    "Invoice Number",
    "Invoice Date",
    "Transaction Type",
    "Order Id",
    "Shipment Id",
    "Shipment Date",
    "Order Date",
    "Quantity",
    "Item Description",
    "Asin",
    "Hsn/sac",
    "Sku",
    "Ship From State",
    "Ship To State",
    "Ship To Country",
    "Invoice Amount",
    "Tax Exclusive Gross",
    "Total Tax Amount",
    "Cgst Rate",
    "Sgst Rate",
    "Igst Rate",
    "Cgst Tax",
    "Sgst Tax",
    "Igst Tax",
    "Principal Amount",
    "Principal Amount Basis",
    "Warehouse Id",
    "Fulfillment Channel",
    "Credit Note No",
    "Credit Note Date",
    "Customer Bill To Gstid",
]

FLIPKART_HEADER = [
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


def _csv(columns: list[str], rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, columns, extrasaction="raise")
    writer.writeheader()
    for row in rows:
        writer.writerow({col: row.get(col, "") for col in columns})
    return buf.getvalue()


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


def _amazon_csv(rows: list[dict[str, str]]) -> str:
    return _csv(AMAZON_MTR_HEADER, rows)


def _flipkart_csv(rows: list[dict[str, str]]) -> str:
    return _csv(FLIPKART_HEADER, rows)


class _MarketplaceCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "mkt_sales.db"
        self.store = WorkspaceStore(self.db_path)
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.headers = {"X-Lemon-CSRF": token}
        prof = self.client.post(
            "/api/v1/workspace/profile",
            json={
                "brand_name": "Lemon Apparel Studio Pvt. Ltd.",
                "brand_gstin": BRAND_GSTIN,
                "brand_state": "MH",
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
            headers=self.headers,
        )
        self.assertEqual(prof.status_code, 200, prof.text)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def _import(
        self,
        *,
        channel: str,
        csv_text: str,
        settlement_csv: str = "",
        **extra,
    ):
        payload = {
            "channel": channel,
            "tax_report_csv": csv_text,
            "settlement_csv": settlement_csv,
            "brand_name": "Lemon Apparel Studio Pvt. Ltd.",
            "recon_date": "2027-01-15",
        }
        payload.update(extra)
        return self.client.post(
            "/api/v1/multichannel/import-csv",
            json=payload,
            headers=self.headers,
        )

    @staticmethod
    def _body(resp) -> dict:
        body = resp.json()
        return body.get("result", body)

    def _prepare(self, period: str) -> tuple[int, dict]:
        resp = self.client.post(
            f"/api/v1/filing/prepare/{period}",
            json={"as_of_date": "2027-01-20"},
            headers=self.headers,
        )
        body = resp.json()
        return resp.status_code, body


class TestMarketplaceSalesGst(_MarketplaceCase):
    def test_multi_month_rows_returns_without_settlement(self) -> None:
        rows = [
            _amazon_row(
                invoice="IN-MH-101",
                invoice_date="05/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
            _amazon_row(
                invoice="IN-KA-102",
                invoice_date="06/12/2026",
                hsn="33049990",
                taxable="2000.00",
                cgst="0.00",
                sgst="0.00",
                igst="360.00",
                ship_to="KA",
            ),
            _amazon_row(
                invoice="IN-DL-103",
                invoice_date="07/12/2026",
                hsn="71171900",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="30.00",
                ship_to="DL",
            ),
            _amazon_row(
                invoice="CN-KL-104",
                invoice_date="20/12/2026",
                txn="Refund",
                order_id="ORD-KL",
                hsn="61091000",
                taxable="700.00",
                cgst="0.00",
                sgst="0.00",
                igst="35.00",
                ship_to="KL",
                credit_note_no="CN-KL-104",
                credit_note_date="20/12/2026",
            ),
            _amazon_row(
                invoice="IN-NOV-105",
                invoice_date="15/11/2026",
                hsn="33049990",
                taxable="5000.00",
                cgst="0.00",
                sgst="0.00",
                igst="900.00",
                ship_to="KA",
            ),
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        body = self._body(resp)
        self.assertEqual(body["safe_end_state"], "auto_verified")
        self.assertEqual(set(body["affected_periods"]), {"122026", "112026"})
        self.assertEqual(body["invoices_total"], 5)
        self.assertEqual(body["invoices_included"], 5)
        self.assertIn(
            "Add the settlement file to check payouts and TCS.",
            body["payout_notes"],
        )
        all_codes = {ex["code"] for ex in body.get("exceptions", [])}
        self.assertNotIn("ECO_TCS_RATE_OR_AMOUNT_MISMATCH", all_codes)
        self.assertNotIn("CHANNEL_PAYOUT_SHORTFALL", all_codes)

        dec_lines = self.store.get_period_marketplace_outward_lines("122026")
        nov_lines = self.store.get_period_marketplace_outward_lines("112026")
        self.assertEqual(len(dec_lines), 4)  # MH sale, KA sale, DL sale, KL credit note
        self.assertEqual(len(nov_lines), 1)
        docs = {line.doc_no for line in dec_lines}
        self.assertIn("IN-MH-101", docs)
        self.assertIn("IN-KA-102", docs)
        self.assertIn("CN-KL-104", docs)
        self.assertNotIn("AMZ-122026-01", docs)

        status = self.store.get_period_marketplace_status("122026")
        self.assertEqual(status["invoices_total"], 4)
        self.assertEqual(status["invoices_included"], 4)
        self.assertEqual(status["problems"], [])
        self.assertEqual(len(status["channels"]), 1)
        self.assertEqual(status["channels"][0]["channel"], "amazon_in")
        self.assertEqual(
            status["channels"][0]["sales_value"], Decimal("3300.00")
        )

    def test_prepare_returns_b2cs_table12_and_table13_from_real_numbers(self) -> None:
        rows = [
            _amazon_row(
                invoice="IN-MH-101",
                invoice_date="05/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
            _amazon_row(
                invoice="IN-KA-102",
                invoice_date="06/12/2026",
                hsn="33049990",
                taxable="2000.00",
                cgst="0.00",
                sgst="0.00",
                igst="360.00",
                ship_to="KA",
            ),
            _amazon_row(
                invoice="IN-DL-103",
                invoice_date="07/12/2026",
                hsn="71171900",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="30.00",
                ship_to="DL",
            ),
            _amazon_row(
                invoice="CN-KL-104",
                invoice_date="20/12/2026",
                txn="Refund",
                order_id="ORD-KL",
                hsn="61091000",
                taxable="700.00",
                cgst="0.00",
                sgst="0.00",
                igst="35.00",
                ship_to="KL",
                credit_note_no="CN-KL-104",
                credit_note_date="20/12/2026",
            ),
            _amazon_row(
                invoice="IN-NOV-105",
                invoice_date="15/11/2026",
                hsn="33049990",
                taxable="5000.00",
                cgst="0.00",
                sgst="0.00",
                igst="900.00",
                ship_to="KA",
            ),
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)

        status_nov, prep_nov = self._prepare("112026")
        self.assertEqual(status_nov, 200, prep_nov)
        b2cs_nov = prep_nov["gstr1_payload"]["b2cs"]
        self.assertEqual(len(b2cs_nov), 1)
        self.assertEqual(b2cs_nov[0]["pos"], "29")
        self.assertEqual(Decimal(str(b2cs_nov[0]["rt"])), Decimal("18"))
        self.assertEqual(Decimal(str(b2cs_nov[0]["txval"])), Decimal("5000.00"))

        status_dec, prep_dec = self._prepare("122026")
        self.assertIn(status_dec, (200, 422), prep_dec)
        b2cs = prep_dec["gstr1_payload"]["b2cs"]
        by_key = {
            (row["pos"], Decimal(str(row["rt"]))): Decimal(str(row["txval"]))
            for row in b2cs
        }
        self.assertEqual(by_key[("27", Decimal("5"))], Decimal("1000.00"))
        self.assertEqual(by_key[("29", Decimal("18"))], Decimal("2000.00"))
        self.assertEqual(by_key[("07", Decimal("3"))], Decimal("1000.00"))
        self.assertEqual(by_key[("32", Decimal("5"))], Decimal("-700.00"))
        self.assertEqual(by_key[("32", Decimal("5"))], Decimal("-700.00"))
        self.assertNotIn(("27", Decimal("18")), by_key)

        hsn_rows = (
            prep_dec["gstr1_payload"]["hsn"]["hsn_b2b"]
            + prep_dec["gstr1_payload"]["hsn"]["hsn_b2c"]
        )
        hsn_codes = {row["hsn_sc"] for row in hsn_rows}
        self.assertEqual(hsn_codes, {"61091000", "33049990", "71171900"})

        doc_det = prep_dec["gstr1_payload"]["doc_issue"]["doc_det"]
        docs_by_num = {entry["doc_num"]: entry["docs"] for entry in doc_det}
        invoice_docs = docs_by_num[1]
        invoice_numbers = {
            val for row in invoice_docs for val in (row["from"], row["to"])
        }
        self.assertIn("IN-MH-101", invoice_numbers)
        self.assertIn("IN-KA-102", invoice_numbers)
        self.assertNotIn("AMZ-122026-01", invoice_numbers)
        credit_docs = docs_by_num[5]
        self.assertEqual(len(credit_docs), 1)
        self.assertEqual(credit_docs[0]["from"], "CN-KL-104")

    def test_business_invoice_uses_b2b_real_invoice_number(self) -> None:
        buyer_gstin = "29AABCL1234C1Z0"
        self.assertTrue(validate_gstin(buyer_gstin).valid)
        rows = [
            _amazon_row(
                invoice="B2B-7788",
                invoice_date="10/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="180.00",
                ship_to="KA",
                buyer_gstin=buyer_gstin,
            )
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual(len(lines), 1)
        line = lines[0]
        self.assertEqual(line.supply_kind, "b2b")
        self.assertEqual(line.recipient_gstin, buyer_gstin)
        self.assertEqual(line.doc_no, "B2B-7788")
        self.assertEqual(line.invoice_number, "B2B-7788")
        self.assertEqual(line.place_of_supply, "29")

        status_code, prep = self._prepare("122026")
        self.assertEqual(status_code, 200, prep)
        b2b = prep["gstr1_payload"]["b2b"]
        self.assertEqual(len(b2b), 1)
        self.assertEqual(b2b[0]["ctin"], buyer_gstin)
        self.assertEqual(b2b[0]["inv"][0]["inum"], "B2B-7788")

    def test_consumer_and_business_uploads_merge_and_idempotent(self) -> None:
        consumer = _amazon_csv(
            [
                _amazon_row(
                    invoice="CON-101",
                    invoice_date="03/12/2026",
                    hsn="61091000",
                    taxable="1000.00",
                    cgst="25.00",
                    sgst="25.00",
                ),
                _amazon_row(
                    invoice="CON-102",
                    invoice_date="04/12/2026",
                    hsn="33049990",
                    taxable="2000.00",
                    cgst="0.00",
                    sgst="0.00",
                    igst="360.00",
                    ship_to="KA",
                ),
            ]
        )
        business = _amazon_csv(
            [
                _amazon_row(
                    invoice="BUS-201",
                    invoice_date="05/12/2026",
                    hsn="71171900",
                    taxable="3000.00",
                    cgst="0.00",
                    sgst="0.00",
                    igst="540.00",
                    ship_to="KA",
                    buyer_gstin="29AABCL1234C1Z0",
                )
            ]
        )
        r1 = self._import(channel="amazon_in", csv_text=consumer)
        r2 = self._import(channel="amazon_in", csv_text=business)
        self.assertIn(r1.status_code, (200, 422), r1.text)
        self.assertIn(r2.status_code, (200, 422), r2.text)
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual({line.doc_no for line in lines}, {"CON-101", "CON-102", "BUS-201"})
        runs_after_two = len(self.store.list_marketplace_sales_runs(return_period="122026"))

        status_after_two = self.store.get_period_marketplace_status("122026")
        self.assertEqual(status_after_two["invoices_total"], 3)
        self.assertEqual(status_after_two["invoices_included"], 3)

        r3 = self._import(channel="amazon_in", csv_text=business)
        self.assertIn(r3.status_code, (200, 422), r3.text)
        lines_again = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual({line.doc_no for line in lines_again}, {"CON-101", "CON-102", "BUS-201"})
        self.assertEqual(len(lines_again), 3)
        self.assertEqual(
            len(self.store.list_marketplace_sales_runs(return_period="122026")),
            runs_after_two,
        )
        status_after_three = self.store.get_period_marketplace_status("122026")
        self.assertEqual(status_after_three["invoices_total"], 3)
        self.assertEqual(status_after_three["invoices_included"], 3)

    def test_invoice_with_two_rates_emits_two_lines(self) -> None:
        rows = [
            _amazon_row(
                invoice="MIX-555",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
            _amazon_row(
                invoice="MIX-555",
                invoice_date="09/12/2026",
                hsn="33049990",
                taxable="1000.00",
                cgst="90.00",
                sgst="90.00",
                ship_to="MH",
            ),
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        body = self._body(resp)
        self.assertEqual(body["invoices_total"], 1)
        self.assertEqual(body["invoices_included"], 1)
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual(len(lines), 2)
        self.assertEqual({line.doc_no for line in lines}, {"MIX-555"})
        self.assertEqual(
            sorted(line.gst_rate_pct for line in lines),
            [Decimal("5"), Decimal("18")],
        )

    def test_unclear_rate_left_out_in_gst_problems_and_status(self) -> None:
        rows = [
            _amazon_row(
                invoice="BAD-RATE",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="115.00",
                ship_to="KA",
            ),
            _amazon_row(
                invoice="GOOD-1",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertEqual(resp.status_code, 422, resp.text)
        body = self._body(resp)
        self.assertEqual(body["safe_end_state"], "needs_review")
        self.assertEqual(body["invoices_total"], 2)
        self.assertEqual(body["invoices_included"], 1)
        problems = body["gst_problems"]
        self.assertEqual(len(problems), 1)
        self.assertEqual(problems[0]["code"], "MARKETPLACE_RATE_UNCLEAR")
        self.assertEqual(problems[0]["severity"], "needs_review")
        self.assertEqual(Decimal(str(problems[0]["amount_diff"])), Decimal("1000.00"))
        self.assertIn("has Rs 115.00 GST on Rs 1000.00", problems[0]["narration"])
        self.assertTrue(
            body["plain_english_summary"].startswith("Saved 1 of 2 Amazon invoices for Dec 2026.")
        )
        self.assertIn("1 needs a look", body["plain_english_summary"])

        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual([line.doc_no for line in lines], ["GOOD-1"])
        status = self.store.get_period_marketplace_status("122026")
        self.assertEqual(status["invoices_total"], 2)
        self.assertEqual(status["invoices_included"], 1)
        self.assertEqual(
            [p.code for p in status["problems"]], ["MARKETPLACE_RATE_UNCLEAR"]
        )

    def test_other_seller_gstin_rows_left_out_with_one_problem(self) -> None:
        rows = [
            _amazon_row(
                invoice="OWN-1",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
            ),
            _amazon_row(
                invoice="OTHER-1",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="20000.00",
                cgst="0.00",
                sgst="0.00",
                igst="3600.00",
                ship_to="KA",
                seller_gstin=OTHER_GSTIN,
            ),
            _amazon_row(
                invoice="OTHER-2",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="25000.00",
                cgst="0.00",
                sgst="0.00",
                igst="4500.00",
                ship_to="KA",
                seller_gstin=OTHER_GSTIN,
            ),
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertEqual(resp.status_code, 422, resp.text)
        body = self._body(resp)
        self.assertEqual(body["safe_end_state"], "needs_review")
        self.assertEqual(body["invoices_total"], 1)
        self.assertEqual(body["invoices_included"], 1)
        problems = body["gst_problems"]
        self.assertEqual(len(problems), 1)
        problem = problems[0]
        self.assertEqual(problem["code"], "MARKETPLACE_OTHER_GSTIN")
        self.assertEqual(
            problem["narration"],
            f"2 Amazon rows (Rs 45000.00) belong to GST number {OTHER_GSTIN}. "
            "They go in that number's return, not this one.",
        )
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual([line.doc_no for line in lines], ["OWN-1"])
        status = self.store.get_period_marketplace_status("122026")
        self.assertEqual(status["invoices_total"], 1)
        self.assertEqual([p.code for p in status["problems"]], ["MARKETPLACE_OTHER_GSTIN"])

    def test_brand_over_5_crore_keeps_hsn_and_not_blocked(self) -> None:
        prof = self.client.post(
            "/api/v1/workspace/profile",
            json={
                "brand_name": "Large Brand Pvt. Ltd.",
                "brand_gstin": BRAND_GSTIN,
                "brand_state": "MH",
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "80000000.00",
            },
            headers=self.headers,
        )
        self.assertEqual(prof.status_code, 200, prof.text)
        rows = [
            _amazon_row(
                invoice="HSN-1",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
            )
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        status_code, prep = self._prepare("122026")
        self.assertEqual(status_code, 200, prep)
        codes = {ex["code"] for ex in prep.get("exceptions", [])}
        self.assertNotIn("TABLE12_OUTWARD_HSN_INVALID", codes)
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual(lines[0].hsn_code, "61091000")

    def test_short_settlement_saves_gst_and_needs_review(self) -> None:
        rows = [
            _amazon_row(
                invoice="SET-1",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
            )
        ]
        # Amazon settlement V2 short payout: expected 1050 - TCS 5 = 1045, but payout only 1000.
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
                "SET-1",
                "08.12.2026",
                "09.12.2026",
                "09.12.2026 10:00:00 UTC",
                "1000.00",
                "INR",
                "",
                "",
                "",
                "",
                "",
                "",
                "",
            ],
            [
                "",
                "",
                "",
                "",
                "",
                "",
                "Order",
                "ORD-SET-1",
                "SKU-A",
                "09.12.2026 10:00:00 UTC",
                "ItemPrice",
                "Principal",
                "1000.00",
            ],
            [
                "",
                "",
                "",
                "",
                "",
                "",
                "Order",
                "ORD-SET-1",
                "SKU-A",
                "09.12.2026 10:00:00 UTC",
                "ItemPrice",
                "Tax",
                "50.00",
            ],
            [
                "",
                "",
                "",
                "",
                "",
                "",
                "Order",
                "ORD-SET-1",
                "SKU-A",
                "09.12.2026 10:00:00 UTC",
                "ItemWithheldTax",
                "TCS CGST",
                "-2.50",
            ],
            [
                "",
                "",
                "",
                "",
                "",
                "",
                "Order",
                "ORD-SET-1",
                "SKU-A",
                "09.12.2026 10:00:00 UTC",
                "ItemWithheldTax",
                "TCS SGST",
                "-2.50",
            ],
        ]
        buf = io.StringIO()
        csv.writer(buf, delimiter="\t", lineterminator="\n").writerows(settlement_rows)
        resp = self._import(
            channel="amazon_in",
            csv_text=_amazon_csv(rows),
            settlement_csv=buf.getvalue(),
        )
        self.assertEqual(resp.status_code, 422, resp.text)
        body = self._body(resp)
        self.assertEqual(body["safe_end_state"], "needs_review")
        self.assertTrue(body["payout_notes"])
        self.assertTrue(
            any("payout" in note.lower() or "shortfall" in note.lower() for note in body["payout_notes"])
        )
        self.assertTrue(body["plain_english_summary"].startswith("Saved 1 of 1 Amazon invoices"))
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual([line.doc_no for line in lines], ["SET-1"])

    def test_unreadable_report_422_hard_block_saves_nothing(self) -> None:
        resp = self._import(channel="amazon_in", csv_text="a,b,c\n1,2,3\n")
        self.assertEqual(resp.status_code, 422, resp.text)
        body = self._body(resp)
        self.assertEqual(body["safe_end_state"], "hard_integrity_block")
        self.assertEqual(self.store.list_marketplace_sales_runs(), [])
        self.assertEqual(self.store.get_period_marketplace_outward_lines("122026"), [])

    def test_bad_row_date_in_tax_report_422_hard_block_saves_nothing(self) -> None:
        rows = [
            _amazon_row(
                invoice="BAD-DATE",
                invoice_date="31/13/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
            )
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertEqual(resp.status_code, 422, resp.text)
        body = self._body(resp)
        self.assertEqual(body["safe_end_state"], "hard_integrity_block")
        self.assertEqual(self.store.list_marketplace_sales_runs(), [])

    def test_delete_requires_confirm_and_removes_month(self) -> None:
        rows = [
            _amazon_row(
                invoice="DEL-1",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
            )
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        self.assertTrue(self.store.get_period_marketplace_outward_lines("122026"))

        no_confirm = self.client.request(
            "DELETE",
            "/api/v1/multichannel/runs/amazon_in/122026",
            json={"confirm": False},
            headers=self.headers,
        )
        self.assertEqual(no_confirm.status_code, 422, no_confirm.text)
        self.assertTrue(self.store.get_period_marketplace_outward_lines("122026"))

        missing_body = self.client.delete(
            "/api/v1/multichannel/runs/amazon_in/122026",
            headers=self.headers,
        )
        self.assertEqual(missing_body.status_code, 422, missing_body.text)
        self.assertTrue(self.store.get_period_marketplace_outward_lines("122026"))

        ok = self.client.request(
            "DELETE",
            "/api/v1/multichannel/runs/amazon_in/122026",
            json={"confirm": True},
            headers=self.headers,
        )
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertEqual(self.store.get_period_marketplace_outward_lines("122026"), [])
        status = self.store.get_period_marketplace_status("122026")
        self.assertEqual(status["invoices_total"], 0)
        self.assertEqual(status["channels"], [])

    def test_flipkart_sale_and_return_from_rows(self) -> None:
        rows = [
            _flipkart_row(
                invoice="FLK-SALE-1",
                invoice_date="09/12/2026",
                event="Sale",
                sub_type="Sale",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
                order_id="OD-S1",
                item_id="OD-S1-1",
            ),
            _flipkart_row(
                invoice="FLK-CN-2",
                invoice_date="10/12/2026",
                event="Customer Return",
                sub_type="Return",
                hsn="61091000",
                taxable="200.00",
                cgst="0.00",
                sgst="0.00",
                igst="10.00",
                ship_to="KA",
                order_id="OD-S1",
                item_id="OD-S1-1",
            ),
        ]
        resp = self._import(channel="flipkart", csv_text=_flipkart_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        body = self._body(resp)
        self.assertEqual(body["invoices_total"], 2)
        self.assertEqual(body["invoices_included"], 2)
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual(len(lines), 2)
        by_kind = {line.supply_kind: line for line in lines}
        self.assertIn("b2c", by_kind)
        self.assertIn("cdnr_credit_note", by_kind)
        self.assertEqual(by_kind["b2c"].doc_no, "FLK-SALE-1")
        self.assertEqual(by_kind["cdnr_credit_note"].doc_no, "FLK-CN-2")
        self.assertTrue(by_kind["cdnr_credit_note"].orig_doc_no)
        status_code, prep = self._prepare("122026")
        self.assertIn(status_code, (200, 422), prep)
        self.assertEqual(len(prep["gstr1_payload"]["b2cs"]), 2)

    def test_return_with_credit_note_date_other_month(self) -> None:
        rows = [
            _amazon_row(
                invoice="CN-DEC-1",
                invoice_date="20/11/2026",
                txn="Refund",
                hsn="61091000",
                taxable="500.00",
                cgst="0.00",
                sgst="0.00",
                igst="25.00",
                ship_to="KA",
                credit_note_no="CN-DEC-1",
                credit_note_date="02/12/2026",
            ),
            _amazon_row(
                invoice="SALE-NOV-1",
                invoice_date="10/11/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        body = self._body(resp)
        self.assertEqual(set(body["affected_periods"]), {"112026", "122026"})
        dec_lines = self.store.get_period_marketplace_outward_lines("122026")
        nov_lines = self.store.get_period_marketplace_outward_lines("112026")
        self.assertEqual([line.doc_no for line in dec_lines], ["CN-DEC-1"])
        self.assertEqual([line.doc_no for line in nov_lines], ["SALE-NOV-1"])

    def test_mixed_heads_and_unknown_state_left_out(self) -> None:
        rows = [
            _amazon_row(
                invoice="MIXED-HEAD",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="90.00",
                sgst="90.00",
                igst="10.00",
                ship_to="KA",
            ),
            _amazon_row(
                invoice="BAD-STATE",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="ZZ",
            ),
            _amazon_row(
                invoice="OK-1",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertEqual(resp.status_code, 422, resp.text)
        body = self._body(resp)
        codes = {p["code"] for p in body["gst_problems"]}
        self.assertIn("MARKETPLACE_RATE_UNCLEAR", codes)
        self.assertIn("MARKETPLACE_STATE_MISSING", codes)
        mixed = [p for p in body["gst_problems"] if "mixed GST heads" in p["narration"]]
        self.assertEqual(len(mixed), 1)
        self.assertEqual(body["invoices_total"], 3)
        self.assertEqual(body["invoices_included"], 1)
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual([line.doc_no for line in lines], ["OK-1"])

    def test_more_than_10_problems_capped_with_summary(self) -> None:
        rows = [
            _amazon_row(
                invoice=f"BAD-{i:02d}",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="115.00",
                ship_to="KA",
            )
            for i in range(12)
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertEqual(resp.status_code, 422, resp.text)
        body = self._body(resp)
        self.assertEqual(body["invoices_total"], 12)
        self.assertEqual(body["invoices_included"], 0)
        problems = body["gst_problems"]
        self.assertEqual(len(problems), 11)
        self.assertEqual(problems[-1]["code"], "MARKETPLACE_RATE_UNCLEAR")
        self.assertIn("2 more", problems[-1]["narration"])
        self.assertEqual(self.store.get_period_marketplace_outward_lines("122026"), [])

    def test_request_return_period_validation_and_default_none(self) -> None:
        req = MarketplaceCSVImportRequest(
            channel=SalesChannel.AMAZON_IN,
            tax_report_csv="a,b\n1,2",
        )
        self.assertIsNone(req.return_period)
        with self.assertRaises(ValueError):
            MarketplaceCSVImportRequest(
                channel=SalesChannel.AMAZON_IN,
                tax_report_csv="a,b\n1,2",
                return_period="2026-12",
            )

    def test_old_summary_row_without_new_keys_still_reads(self) -> None:
        # Old rows stored a flat MultiChannelReconResult JSON. Status must not crash.
        import sqlite3

        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO marketplace_sales_runs "
                "(run_id, company_id, return_period, channel, summary_json, outward_lines_json, created_at) "
                "VALUES ('OLD-1', 'default', '102026', 'amazon_in', ?, ?, '2026-10-31T00:00:00+00:00')",
                (
                    '{"safe_end_state": "auto_verified", "brand_name": "Old", "return_period": "102026"}',
                    "[]",
                ),
            )
            conn.commit()
        finally:
            conn.close()
        runs = self.store.list_marketplace_sales_runs(return_period="102026")
        self.assertEqual(len(runs), 1)
        status = self.store.get_period_marketplace_status("102026")
        self.assertEqual(status["invoices_total"], 0)
        self.assertEqual(status["invoices_included"], 0)
        self.assertEqual(
            [problem.code for problem in status["problems"]],
            ["MARKETPLACE_UPLOAD_AGAIN"],
        )
        self.assertEqual(status["channels"][0]["channel"], "amazon_in")


    # ------------------------------------------------------------------
    # Fix list 1 tests
    # ------------------------------------------------------------------
    def _fab_flipkart_rows(self) -> list[dict[str, str]]:
        return [
            _flipkart_row(
                invoice="FAB1",
                invoice_date="05/12/2026",
                event="Sale",
                sub_type="Sale",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
                order_id="FAB-ORD-1",
                item_id="FAB-ORD-1-1",
            ),
            _flipkart_row(
                invoice="FAB2",
                invoice_date="05/12/2026",
                event="Sale",
                sub_type="Sale",
                taxable="2000.00",
                cgst="50.00",
                sgst="50.00",
                ship_to="MH",
                order_id="FAB-ORD-2",
                item_id="FAB-ORD-2-1",
            ),
            _flipkart_row(
                invoice="FAB1",
                invoice_date="06/12/2026",
                event="Customer Return",
                sub_type="Return",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
                order_id="FAB-ORD-1",
                item_id="FAB-ORD-1-1",
            ),
        ]

    def test_f1_flipkart_return_same_number_not_added_to_sale(self) -> None:
        sale_rows = self._fab_flipkart_rows()[:2]
        return_row = self._fab_flipkart_rows()[2]
        resp = self._import(
            channel="flipkart",
            csv_text=_flipkart_csv([*sale_rows, return_row]),
        )
        self.assertIn(resp.status_code, (200, 422), resp.text)
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual(
            sorted(line.doc_no for line in lines), ["CN-FAB1", "FAB1", "FAB2"]
        )
        by_doc = {line.doc_no: line for line in lines}
        self.assertEqual(by_doc["CN-FAB1"].supply_kind, "cdnr_credit_note")
        self.assertEqual(by_doc["CN-FAB1"].orig_doc_no, "FAB1")

        status_code, prep = self._prepare("122026")
        self.assertEqual(status_code, 200, prep)
        b2cs = prep["gstr1_payload"]["b2cs"]
        intra = [
            row
            for row in b2cs
            if row["pos"] == "27" and Decimal(str(row["rt"])) == Decimal("5")
        ]
        self.assertEqual(len(intra), 1)
        self.assertEqual(Decimal(str(intra[0]["txval"])), Decimal("2000.00"))
        self.assertEqual(Decimal(str(intra[0].get("camt", "0"))), Decimal("50.00"))
        self.assertEqual(Decimal(str(intra[0].get("samt", "0"))), Decimal("50.00"))
        doc_det = prep["gstr1_payload"]["doc_issue"]["doc_det"]
        docs_by_num = {entry["doc_num"]: entry["docs"] for entry in doc_det}
        self.assertEqual(
            sum(int(row["totnum"]) for row in docs_by_num[1]), 2
        )
        self.assertEqual(docs_by_num[5][0]["from"], "CN-FAB1")
        self.assertEqual(docs_by_num[5][0]["totnum"], 1)

    def test_f2_flipkart_sales_and_return_split_across_files_idempotent(self) -> None:
        rows = self._fab_flipkart_rows()
        file1 = _flipkart_csv(rows[:2])
        file2 = _flipkart_csv([rows[2]])
        r1 = self._import(channel="flipkart", csv_text=file1)
        self.assertIn(r1.status_code, (200, 422), r1.text)
        r2 = self._import(channel="flipkart", csv_text=file2)
        self.assertIn(r2.status_code, (200, 422), r2.text)
        lines1 = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual(
            sorted(line.doc_no for line in lines1), ["CN-FAB1", "FAB1", "FAB2"]
        )
        runs_before = len(
            self.store.list_marketplace_sales_runs(
                return_period="122026", channel="flipkart"
            )
        )
        r3 = self._import(channel="flipkart", csv_text=file2)
        self.assertIn(r3.status_code, (200, 422), r3.text)
        lines2 = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual(
            sorted(line.doc_no for line in lines2), ["CN-FAB1", "FAB1", "FAB2"]
        )
        self.assertEqual(
            len(
                self.store.list_marketplace_sales_runs(
                    return_period="122026", channel="flipkart"
                )
            ),
            runs_before,
        )
        status = self.store.get_period_marketplace_status("122026")
        self.assertEqual(status["invoices_total"], 3)
        self.assertEqual(status["invoices_included"], 3)

    def test_f2_flipkart_return_file_before_sales_file_same_result(self) -> None:
        rows = self._fab_flipkart_rows()
        r_return = self._import(channel="flipkart", csv_text=_flipkart_csv([rows[2]]))
        self.assertIn(r_return.status_code, (200, 422), r_return.text)
        r_sales = self._import(channel="flipkart", csv_text=_flipkart_csv(rows[:2]))
        self.assertIn(r_sales.status_code, (200, 422), r_sales.text)
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual(
            sorted(line.doc_no for line in lines), ["CN-FAB1", "FAB1", "FAB2"]
        )
        by_doc = {line.doc_no: line for line in lines}
        self.assertEqual(by_doc["CN-FAB1"].supply_kind, "cdnr_credit_note")
        self.assertEqual(by_doc["CN-FAB1"].orig_doc_no, "FAB1")
        status = self.store.get_period_marketplace_status("122026")
        self.assertEqual(status["invoices_total"], 3)
        self.assertEqual(status["invoices_included"], 3)

    def test_f3_return_doc_date_is_credit_note_date(self) -> None:
        buyer = "29AABCL1234C1Z0"
        rows = [
            _amazon_row(
                invoice="INV-77",
                invoice_date="04/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="180.00",
                ship_to="KA",
                buyer_gstin=buyer,
            ),
            _amazon_row(
                invoice="INV-77",
                invoice_date="04/12/2026",
                txn="Refund",
                order_id="ORD-77",
                hsn="61091000",
                taxable="500.00",
                cgst="0.00",
                sgst="0.00",
                igst="90.00",
                ship_to="KA",
                buyer_gstin=buyer,
                credit_note_no="CN-77",
                credit_note_date="20/12/2026",
            ),
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        lines = self.store.get_period_marketplace_outward_lines("122026")
        cn_line = [line for line in lines if line.doc_no == "CN-77"]
        self.assertEqual(len(cn_line), 1)
        from datetime import date as _date

        self.assertEqual(cn_line[0].doc_date, _date(2026, 12, 20))
        status_code, prep = self._prepare("122026")
        self.assertIn(status_code, (200, 422), prep)
        cdnr_notes = [
            note
            for bucket in prep["gstr1_payload"]["cdnr"]
            for note in bucket["nt"]
        ]
        matching = [note for note in cdnr_notes if note["nt_num"] == "CN-77"]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["nt_dt"], "20-12-2026")

    def test_f4_return_without_cn_date_uses_later_of_main_and_invoice_month(self) -> None:
        rows = [
            _amazon_row(
                invoice="NOV-A",
                invoice_date="05/11/2026",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
            _amazon_row(
                invoice="NOV-B",
                invoice_date="10/11/2026",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
            _amazon_row(
                invoice="D-1",
                invoice_date="02/12/2026",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
            _amazon_row(
                invoice="D-1",
                invoice_date="02/12/2026",
                txn="Refund",
                order_id="ORD-D1",
                taxable="500.00",
                cgst="12.50",
                sgst="12.50",
                ship_to="MH",
                credit_note_no="CN-D1",
            ),
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        from datetime import date as _date

        dec_lines = self.store.get_period_marketplace_outward_lines("122026")
        nov_lines = self.store.get_period_marketplace_outward_lines("112026")
        dec_docs = {line.doc_no: line for line in dec_lines}
        self.assertIn("CN-D1", dec_docs)
        self.assertNotIn("CN-D1", {line.doc_no for line in nov_lines})
        self.assertEqual(dec_docs["CN-D1"].doc_date, _date(2026, 12, 2))

    def test_f5_return_without_cn_date_uses_month_end_when_invoice_other_month(self) -> None:
        rows = [
            _amazon_row(
                invoice="NOV-ONLY",
                invoice_date="15/11/2026",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
            _amazon_row(
                invoice="DEC-A",
                invoice_date="05/12/2026",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
            _amazon_row(
                invoice="DEC-B",
                invoice_date="06/12/2026",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
            _amazon_row(
                invoice="NOV-ONLY",
                invoice_date="15/11/2026",
                txn="Refund",
                order_id="ORD-NOV1",
                taxable="500.00",
                cgst="12.50",
                sgst="12.50",
                ship_to="MH",
                credit_note_no="CN-NOV1",
            ),
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        from datetime import date as _date

        dec_lines = {
            line.doc_no: line
            for line in self.store.get_period_marketplace_outward_lines("122026")
        }
        self.assertIn("CN-NOV1", dec_lines)
        self.assertEqual(dec_lines["CN-NOV1"].doc_date, _date(2026, 12, 31))

    def test_f6_counts_from_stored_and_problems_capped_in_response_status(self) -> None:
        rows = [
            _amazon_row(
                invoice=f"BAD-{i:02d}",
                invoice_date="09/12/2026",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="115.00",
                ship_to="KA",
            )
            for i in range(12)
        ]
        rows.append(
            _amazon_row(
                invoice="GOOD-1",
                invoice_date="09/12/2026",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            )
        )
        csv_text = _amazon_csv(rows)
        for upload_no in range(3):
            resp = self._import(channel="amazon_in", csv_text=csv_text)
            self.assertEqual(resp.status_code, 422, f"upload {upload_no}: {resp.text}")
            body = self._body(resp)
            self.assertEqual(body["invoices_total"], 13)
            self.assertEqual(body["invoices_included"], 1)
            self.assertEqual(len(body["gst_problems"]), 11)
            self.assertIn("2 more", body["gst_problems"][-1]["narration"])
            status = self.store.get_period_marketplace_status("122026")
            self.assertEqual(status["invoices_total"], 13)
            self.assertEqual(status["invoices_included"], 1)
            self.assertEqual(len(status["problems"]), 11)
            self.assertIn("2 more", status["problems"][-1].narration)
            runs = self.store.list_marketplace_sales_runs(
                return_period="122026", channel="amazon_in"
            )
            stored_problems = runs[0].summary.get("gst_problems", [])
            self.assertEqual(len(stored_problems), 12)

    def test_f7_legacy_row_problem_and_replaced_on_next_upload(self) -> None:
        import json
        import sqlite3

        legacy_line = {
            "doc_no": "AMZ-122026-01",
            "invoice_number": "AMZ-122026-01",
            "supply_kind": "b2c",
            "recipient_gstin": "",
            "place_of_supply": "27",
            "hsn_code": "",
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
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute(
                "INSERT INTO marketplace_sales_runs "
                "(run_id, company_id, return_period, channel, summary_json, outward_lines_json, created_at) "
                "VALUES ('OLD-AMZ-1', 'default', '122026', 'amazon_in', ?, ?, '2026-12-01T00:00:00+00:00')",
                (
                    json.dumps(
                        {
                            "safe_end_state": "auto_verified",
                            "brand_name": "Old",
                            "return_period": "122026",
                        }
                    ),
                    json.dumps([legacy_line]),
                ),
            )
            conn.commit()
        finally:
            conn.close()

        status_before = self.store.get_period_marketplace_status("122026")
        self.assertEqual(status_before["invoices_total"], 1)
        self.assertEqual(status_before["invoices_included"], 1)
        codes = {problem.code for problem in status_before["problems"]}
        self.assertIn("MARKETPLACE_UPLOAD_AGAIN", codes)
        upload_problem = [
            p for p in status_before["problems"] if p.code == "MARKETPLACE_UPLOAD_AGAIN"
        ][0]
        self.assertEqual(
            upload_problem.narration,
            "Upload the Amazon report for Dec 2026 again. Lemon had saved only totals "
            "per state, without invoice numbers and product codes.",
        )
        self.assertEqual(upload_problem.severity.value, "needs_review")

        real_rows = [
            _amazon_row(
                invoice="REAL-1",
                invoice_date="05/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            )
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(real_rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual([line.doc_no for line in lines], ["REAL-1"])
        status_after = self.store.get_period_marketplace_status("122026")
        self.assertEqual(status_after["invoices_total"], 1)
        self.assertEqual(status_after["invoices_included"], 1)
        self.assertNotIn(
            "MARKETPLACE_UPLOAD_AGAIN",
            {problem.code for problem in status_after["problems"]},
        )
        channel = status_after["channels"][0]
        self.assertEqual(channel["sales_value"], Decimal("1000.00"))

    def test_f8_point5_one_invoice_two_states_or_customers_left_out(self) -> None:
        buyer_mh = "27AABCZ5544K1ZW"
        buyer_ka = "29AABCL1234C1Z0"
        rows = [
            _amazon_row(
                invoice="IN-9",
                invoice_date="09/12/2026",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
            _amazon_row(
                invoice="IN-9",
                invoice_date="09/12/2026",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="180.00",
                ship_to="KA",
            ),
            _amazon_row(
                invoice="IN-CUST",
                invoice_date="09/12/2026",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="180.00",
                ship_to="KA",
                buyer_gstin=buyer_ka,
            ),
            _amazon_row(
                invoice="IN-CUST",
                invoice_date="09/12/2026",
                taxable="500.00",
                cgst="0.00",
                sgst="0.00",
                igst="90.00",
                ship_to="KA",
                buyer_gstin=buyer_mh,
            ),
            _amazon_row(
                invoice="OK-MIXED-RATE",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="0.00",
                ship_to="MH",
            ),
            _amazon_row(
                invoice="OK-MIXED-RATE",
                invoice_date="09/12/2026",
                hsn="33049990",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
            ),
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertEqual(resp.status_code, 422, resp.text)
        body = self._body(resp)
        unclear = [
            p
            for p in body["gst_problems"]
            if p["code"] == "MARKETPLACE_INVOICE_UNCLEAR"
        ]
        self.assertEqual(len(unclear), 2)
        self.assertTrue(
            any(
                p["narration"]
                == "Amazon invoice IN-9 has rows for more than one state or customer, "
                "so it is not in the return yet."
                for p in unclear
            )
        )
        self.assertTrue(all(p["severity"] == "needs_review" for p in unclear))
        self.assertTrue(all(p["metadata"].get("left_out") is True for p in unclear))
        self.assertEqual(body["invoices_total"], 3)
        self.assertEqual(body["invoices_included"], 1)
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual({line.doc_no for line in lines}, {"OK-MIXED-RATE"})
        self.assertEqual(len(lines), 2)

    def test_f8_point6_invalid_buyer_gstin_kept_as_consumer_with_problem(self) -> None:
        rows = [
            _amazon_row(
                invoice="IN-9",
                invoice_date="09/12/2026",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="180.00",
                ship_to="KA",
                buyer_gstin="29ABC",
            )
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertEqual(resp.status_code, 422, resp.text)
        body = self._body(resp)
        problems = [
            p
            for p in body["gst_problems"]
            if p["code"] == "MARKETPLACE_BUYER_GSTIN_INVALID"
        ]
        self.assertEqual(len(problems), 1)
        problem = problems[0]
        self.assertEqual(problem["severity"], "needs_review")
        self.assertIs(problem["metadata"].get("left_out"), False)
        self.assertEqual(
            problem["narration"],
            "Amazon invoice IN-9 has a customer GST number that is not valid (29ABC). "
            "It counts as a sale without a GST number, so this customer cannot claim the GST.",
        )
        self.assertEqual(body["invoices_total"], 1)
        self.assertEqual(body["invoices_included"], 1)
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].supply_kind, "b2c")
        self.assertEqual(lines[0].recipient_gstin, "")

    def test_f8_point7_large_consumer_interstate_return_is_cdnur_b2cl(self) -> None:
        rows = [
            _amazon_row(
                invoice="BIG-1",
                invoice_date="05/12/2026",
                taxable="100000.00",
                cgst="0.00",
                sgst="0.00",
                igst="5000.00",
                ship_to="KA",
            ),
            _amazon_row(
                invoice="BIG-1",
                invoice_date="06/12/2026",
                txn="Refund",
                order_id="ORD-BIG",
                taxable="40000.00",
                cgst="0.00",
                sgst="0.00",
                igst="2000.00",
                ship_to="KA",
                credit_note_no="CN-BIG",
            ),
            _amazon_row(
                invoice="SMALL-1",
                invoice_date="05/12/2026",
                taxable="10000.00",
                cgst="0.00",
                sgst="0.00",
                igst="500.00",
                ship_to="KA",
            ),
            _amazon_row(
                invoice="SMALL-1",
                invoice_date="06/12/2026",
                txn="Refund",
                order_id="ORD-SMALL",
                taxable="5000.00",
                cgst="0.00",
                sgst="0.00",
                igst="250.00",
                ship_to="KA",
                credit_note_no="CN-SMALL",
            ),
            _amazon_row(
                invoice="BIG-RET-ONLY",
                invoice_date="07/12/2026",
                txn="Refund",
                order_id="ORD-BIGR",
                taxable="120000.00",
                cgst="0.00",
                sgst="0.00",
                igst="6000.00",
                ship_to="KA",
                credit_note_no="CN-BIGR",
            ),
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        lines = {
            line.doc_no: line
            for line in self.store.get_period_marketplace_outward_lines("122026")
        }
        self.assertEqual(lines["CN-BIG"].supply_kind, "cdnur_credit_note")
        self.assertEqual(lines["CN-BIG"].cdnur_typ, "B2CL")
        self.assertEqual(lines["CN-BIGR"].supply_kind, "cdnur_credit_note")
        self.assertEqual(lines["CN-BIGR"].cdnur_typ, "B2CL")
        self.assertEqual(lines["CN-SMALL"].supply_kind, "cdnr_credit_note")
        self.assertEqual(lines["CN-SMALL"].cdnur_typ, "")

    def test_f8_point8_flipkart_return_original_invoice_number(self) -> None:
        rows = [
            _flipkart_row(
                invoice="FLK-SALE-9",
                invoice_date="05/12/2026",
                event="Sale",
                sub_type="Sale",
                taxable="1000.00",
                cgst="25.00",
                sgst="25.00",
                ship_to="MH",
                order_id="OD-9",
                item_id="OD-9-1",
            ),
            _flipkart_row(
                invoice="CN-9",
                invoice_date="06/12/2026",
                event="Customer Return",
                sub_type="Return",
                taxable="500.00",
                cgst="12.50",
                sgst="12.50",
                ship_to="MH",
                order_id="OD-9",
                item_id="OD-9-1",
            ),
            _flipkart_row(
                invoice="CN-10",
                invoice_date="06/12/2026",
                event="Customer Return",
                sub_type="Return",
                taxable="500.00",
                cgst="12.50",
                sgst="12.50",
                ship_to="MH",
                order_id="OD-10",
                item_id="OD-10-1",
            ),
        ]
        resp = self._import(channel="flipkart", csv_text=_flipkart_csv(rows))
        self.assertIn(resp.status_code, (200, 422), resp.text)
        lines = {
            line.doc_no: line
            for line in self.store.get_period_marketplace_outward_lines("122026")
        }
        self.assertEqual(lines["CN-9"].orig_doc_no, "FLK-SALE-9")
        self.assertEqual(lines["CN-10"].orig_doc_no, "OD-10")

    def test_f8_point9_quantity_tolerance_accepts_5_percent(self) -> None:
        rows = [
            _amazon_row(
                invoice="QTY-12",
                invoice_date="09/12/2026",
                hsn="61091000",
                taxable="1190.52",
                cgst="0.00",
                sgst="0.00",
                igst="59.46",
                ship_to="KA",
                quantity="12",
            )
        ]
        resp = self._import(channel="amazon_in", csv_text=_amazon_csv(rows))
        self.assertEqual(resp.status_code, 200, resp.text)
        body = self._body(resp)
        self.assertEqual(body["gst_problems"], [])
        lines = self.store.get_period_marketplace_outward_lines("122026")
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].gst_rate_pct, Decimal("5"))
        self.assertEqual(lines[0].igst, Decimal("59.46"))


if __name__ == "__main__":
    unittest.main()
