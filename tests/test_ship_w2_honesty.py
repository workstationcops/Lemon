"""Sprint W2-Honesty tests: honest filing status, complete To-Do, non-blocking bills/GSTIN,
bill AI extraction fields, real FX lookup on upload, and full bill editing UI."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.ai.bill_extractor import GEMINI_BILL_SYSTEM_PROMPT, extract_purchase_bill
from src.ai.fx_rates import FxRateQuote
from src.ai.gateway import AIGateway
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.gst import validate_gstin
from src.schema import SafeEndState, SalesReconSummary

ROOT = Path(__file__).resolve().parents[1]
BRAND_GSTIN = "27AABCL1234C1Z4"

SHOPIFY_COLS = [
    "Name",
    "Email",
    "Financial Status",
    "Fulfillment Status",
    "Currency",
    "Subtotal",
    "Shipping",
    "Discount Amount",
    "Taxes",
    "Total",
    "Created at",
    "Shipping Province",
    "Billing Province",
    "Shipping Country",
    "Billing Country",
    "Payment Method",
    "Refunded Amount",
    "Notes",
    "Lineitem quantity",
    "Lineitem name",
    "Lineitem price",
    "Lineitem sku",
    "HSN",
]
SHIP_COLS = [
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
RZP_COLS = [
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


def _mk_gstin(state: str = "27", pan: str = "AABCF1234C") -> str:
    for ch in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        candidate = f"{state}{pan}1Z{ch}"
        if validate_gstin(candidate).valid:
            return candidate
    raise AssertionError("could not generate a valid GSTIN")


def _shopify_csv(rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, SHOPIFY_COLS)
    writer.writeheader()
    for row in rows:
        full = {
            "Email": "a@example.com",
            "Shipping": "0.00",
            "Discount Amount": "0.00",
            "Billing Province": row.get("Shipping Province", ""),
            "Billing Country": row.get("Shipping Country", "IN"),
            "Refunded Amount": "0.00",
            "Lineitem quantity": "1",
            "Lineitem name": "Cotton Tee",
            "Lineitem sku": "TEE-1",
            "HSN": "610910",
        }
        full.update(row)
        subtotal = Decimal(full["Total"]) - Decimal(full["Taxes"])
        full.setdefault("Subtotal", str(subtotal))
        full.setdefault("Currency", "INR")
        full.setdefault("Payment Method", "Razorpay Secure (UPI, Cards)")
        full.setdefault("Financial Status", "paid")
        full.setdefault("Fulfillment Status", "fulfilled")
        full.setdefault("Shipping Country", "IN")
        writer.writerow({k: full.get(k, "") for k in SHOPIFY_COLS})
    return buf.getvalue()


def _order_row(
    oid: str,
    day: int,
    total: str,
    taxes: str,
    *,
    state: str = "MH",
    country: str = "IN",
    currency: str = "INR",
    method: str = "Razorpay Secure (UPI, Cards)",
    status: str = "paid",
    notes: str = "",
) -> dict[str, str]:
    return {
        "Name": oid,
        "Created at": f"2026-12-{day:02d} 11:00:00 +0530",
        "Financial Status": status,
        "Fulfillment Status": "fulfilled",
        "Currency": currency,
        "Taxes": taxes,
        "Total": total,
        "Shipping Province": state,
        "Shipping Country": country,
        "Payment Method": method,
        "Notes": notes,
    }


def _ship_csv(rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, SHIP_COLS)
    writer.writeheader()
    for row in rows:
        full = {
            "Courier Company": "Delhivery",
            "Status": "Delivered",
            "Payment Mode": "Prepaid",
            "COD Amount": "0.00",
            "Remitted Amount": "0.00",
            "Forward Freight": "0.00",
            "RTO Freight": "0.00",
            "Weight Discrepancy": "0.00",
            "Shipped Date": "2026-12-05",
        }
        full.update(row)
        writer.writerow({k: full.get(k, "") for k in SHIP_COLS})
    return buf.getvalue()


def _rzp_csv(rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, RZP_COLS)
    writer.writeheader()
    for row in rows:
        full = {
            "type": "payment",
            "fee": "0.00",
            "tax": "0.00",
            "debit": "0.00",
            "settled_at": "2026-12-20",
        }
        full.update(row)
        full.setdefault("credit", full["amount"])
        writer.writerow({k: full.get(k, "") for k in RZP_COLS})
    return buf.getvalue()


def _clean_sales_csvs() -> tuple[str, str, str]:
    # A clean single intra-state prepaid order with matched shipment & Razorpay payout.
    shopify = _shopify_csv([_order_row("#9001", 2, "1050.00", "50.00")])
    ship = _ship_csv([{"Channel Order ID": "#9001", "AWB Code": "AWB9001", "Order Total": "1050.00"}])
    rzp = _rzp_csv(
        [
            {
                "entity_id": "pay_9001",
                "order_receipt": "#9001",
                "amount": "1050.00",
                "settlement_utr": "UTR9001",
            }
        ]
    )
    return shopify, ship, rzp


setUpModule = hold_december_2026


class TestW2Honesty(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "w2_honesty.db"
        self.store = WorkspaceStore(self.db_path)
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token_resp = self.client.get("/api/v1/security/csrf")
        self.assertEqual(token_resp.status_code, 200)
        self.headers = {"X-Lemon-CSRF": token_resp.json()["csrf_token"]}
        r_prof = self.client.post(
            "/api/v1/workspace/profile",
            headers=self.headers,
            json={
                "brand_name": "Audit Brand",
                "brand_state": "MH",
                "brand_gstin": BRAND_GSTIN,
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
        )
        self.assertEqual(r_prof.status_code, 200, r_prof.text)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def _save_sales(
        self,
        shopify: str,
        ship: str,
        rzp: str,
        *,
        return_period: str = "122026",
    ):
        return self.client.post(
            "/api/v1/workspace/sales/save",
            headers=self.headers,
            json={
                "seller_state": "MH",
                "shopify_csv": shopify,
                "shiprocket_csv": ship,
                "razorpay_csv": rzp,
                "recon_date": "2026-12-31",
                "return_period": return_period,
            },
        )

    def _save_bill(self, draft: dict[str, object]):
        return self.client.post(
            "/api/v1/workspace/bills/save",
            headers=self.headers,
            json={"draft": draft, "booking_date": "2026-12-14", "return_period": "122026"},
        )

    def test_t1_silent_drop_all_sales_exceptions_orders_counts_and_inbox(self) -> None:
        rows = [
            _order_row("#1001", 2, "1050.00", "50.00"),
            _order_row("#1002", 3, "1050.00", "50.00", state=""),
            _order_row("#1003", 4, "9000.00", "0.00", state="CA", country="US", currency="USD"),
            _order_row("#1004", 5, "2100.00", "100.00", state="KA", method="Partial COD"),
            _order_row("#1005", 6, "1180.00", "0.00"),
        ]
        ship = _ship_csv(
            [
                {"Channel Order ID": "#1001", "AWB Code": "AWB1001", "Order Total": "1050.00"},
                {"Channel Order ID": "#1002", "AWB Code": "AWB1002", "Order Total": "1050.00"},
                {"Channel Order ID": "#1003", "AWB Code": "AWB1003", "Order Total": "9000.00"},
                {"Channel Order ID": "#1005", "AWB Code": "AWB1005", "Order Total": "1180.00"},
            ]
        )
        rzp = _rzp_csv(
            [
                {
                    "entity_id": "pay_1001",
                    "order_receipt": "#1001",
                    "amount": "1050.00",
                    "settlement_utr": "UTR1001",
                },
                {
                    "entity_id": "pay_1002",
                    "order_receipt": "#1002",
                    "amount": "1050.00",
                    "settlement_utr": "UTR1002",
                },
                {
                    "entity_id": "pay_1003",
                    "order_receipt": "#1003",
                    "amount": "9000.00",
                    "settlement_utr": "UTR1003",
                },
                {
                    "entity_id": "pay_1005",
                    "order_receipt": "#1005",
                    "amount": "1180.00",
                    "settlement_utr": "UTR1005",
                },
            ]
        )
        r_sales = self._save_sales(_shopify_csv(rows), ship, rzp)
        self.assertEqual(r_sales.status_code, 422, r_sales.text)
        summary_codes = {e["code"] for e in r_sales.json()["summary"]["exceptions"]}
        self.assertTrue(
            {
                "MISSING_BUYER_STATE",
                "NON_INR_ORDER",
                "PARTIAL_COD_SPLIT_UNKNOWN",
                "ZERO_TAX_ON_TAXABLE_GOODS",
            }.issubset(summary_codes)
        )

        r_prep = self.client.post(
            "/api/v1/filing/prepare/122026",
            headers=self.headers,
            json={"as_of_date": "2027-01-05"},
        )
        self.assertEqual(r_prep.status_code, 422, r_prep.text)
        body = r_prep.json()
        self.assertEqual(body["safe_end_state"], "needs_review")
        self.assertNotIn("Verified Cleanly", body["plain_english_summary"])
        self.assertNotIn("Verified Cleanly", body["result"]["plain_english_summary"])
        self.assertEqual(body["result"]["safe_end_state"], "needs_review")
        self.assertEqual(body["orders_total_count"], 5)
        self.assertLess(body["orders_included_count"], body["orders_total_count"])
        self.assertEqual(body["orders_included_count"], 3)
        reasons_blob = "\n".join(body["orders_excluded_reasons"])
        for oid in ("#1002", "#1003"):
            self.assertIn(oid, reasons_blob)
        self.assertNotIn("#1004", reasons_blob)
        filing_codes = {e["code"] for e in body["exceptions"]}
        from src.engine.reconcile_sales import affects_gst_return
        gst_summary_codes = {c for c in summary_codes if affects_gst_return(c)}
        self.assertTrue(gst_summary_codes.issubset(filing_codes))
        self.assertNotIn("PARTIAL_COD_SPLIT_UNKNOWN", filing_codes)
        self.assertNotIn("ORDER_MISSING_SHIPMENT", filing_codes)
        self.assertNotIn("PREPAID_UNSETTLED", filing_codes)
        self.assertTrue(body["money_notes"])

        inbox = self.client.get("/api/v1/founder/inbox", headers=self.headers).json()
        sales_items = [
            it
            for it in inbox["items"]
            if it["action_payload"].get("code") in summary_codes
        ]
        inbox_codes = {it["action_payload"].get("code") for it in sales_items}
        self.assertTrue(summary_codes.issubset(inbox_codes))
        for oid, code in (
            ("#1002", "MISSING_BUYER_STATE"),
            ("#1003", "NON_INR_ORDER"),
            ("#1004", "PARTIAL_COD_SPLIT_UNKNOWN"),
            ("#1005", "ZERO_TAX_ON_TAXABLE_GOODS"),
        ):
            matching = [
                it
                for it in sales_items
                if it["action_payload"].get("code") == code
                and oid in it["plain_reason"]
            ]
            self.assertTrue(matching, f"{code} / {oid} missing from To-Do")
            self.assertNotIn("₹0", matching[0]["rupee_impact_label"])
        self.assertGreater(Decimal(inbox["snapshot"]["money_at_risk_inr"]), Decimal("0.00"))
        self.assertGreater(Decimal(inbox["snapshot"]["money_in_inr"]), Decimal("0.00"))

    def test_empty_month_requires_nil_confirmation(self) -> None:
        r_prep = self.client.post(
            "/api/v1/filing/prepare/112026",
            headers=self.headers,
            json={"as_of_date": "2027-01-05"},
        )
        self.assertEqual(r_prep.status_code, 422, r_prep.text)
        body = r_prep.json()
        self.assertEqual(body["safe_end_state"], "needs_review")
        self.assertNotIn("Verified Cleanly", body["plain_english_summary"])
        self.assertIn(
            "No sales have been uploaded for November 2026 yet. Upload your sales files, or confirm that this is a Nil return.",
            body["plain_english_summary"],
        )
        self.assertEqual(body["orders_total_count"], 0)
        self.assertEqual(body["orders_included_count"], 0)

        r_nil = self.client.post(
            "/api/v1/filing/prepare/112026",
            headers=self.headers,
            json={"as_of_date": "2027-01-05", "nil_return_confirmed": True},
        )
        self.assertEqual(r_nil.status_code, 200, r_nil.text)
        nil_body = r_nil.json()
        self.assertEqual(nil_body["safe_end_state"], "auto_verified")
        self.assertIs(nil_body["result"]["is_nil_return"], True)
        self.assertEqual(nil_body["orders_total_count"], 0)

        # A saved sales run with 0 orders is still "no sales uploaded" until confirmed.
        self.store.save_sales_recon(
            SalesReconSummary(
                safe_end_state=SafeEndState.AUTO_VERIFIED,
                total_orders=0,
                prepaid_orders=0,
                cod_orders=0,
                delivered_or_dispatched_orders=0,
                rto_orders=0,
                cancelled_or_unshipped_orders=0,
            ),
            seller_state="MH",
            recon_date=date(2026, 11, 30),
            return_period="112026",
        )
        r_zero = self.client.post(
            "/api/v1/filing/prepare/112026",
            headers=self.headers,
            json={"as_of_date": "2027-01-05"},
        )
        self.assertEqual(r_zero.status_code, 422, r_zero.text)
        self.assertIn(
            "No sales have been uploaded for November 2026 yet",
            r_zero.json()["plain_english_summary"],
        )

    def test_one_bad_bill_does_not_block_filing_tally_or_ca_audit_pack(self) -> None:
        shopify, ship, rzp = _clean_sales_csvs()
        r_sales = self._save_sales(shopify, ship, rzp)
        self.assertEqual(r_sales.status_code, 200, r_sales.text)

        vendor_gstin = _mk_gstin("27")
        r_good = self._save_bill(
            {
                "bill_id": "GOOD-BILL-1",
                "source": "pdf_digital",
                "vendor_name": "Good Vendor Pvt Ltd",
                "vendor_gstin": vendor_gstin,
                "invoice_no": "GV/100",
                "invoice_date": "2026-12-05",
                "hsn_or_sac": "6109",
                "description": "Cotton tees",
                "taxable_value": "1000.00",
                "cgst": "25.00",
                "sgst": "25.00",
                "igst": "0.00",
                "total_amount": "1050.00",
                "confidence": "0.98",
                "founder_approved": True,
            }
        )
        self.assertEqual(r_good.status_code, 200, r_good.text)
        self.assertEqual(r_good.json()["bill"]["safe_end_state"], "auto_verified")

        r_bad = self._save_bill(
            {
                "bill_id": "BAD-BILL-1",
                "source": "pdf_digital",
                "vendor_name": "Broken Vendor Pvt Ltd",
                "vendor_gstin": _mk_gstin("27", "AABCB9876D"),
                "invoice_no": "BAD/1",
                "invoice_date": "2026-12-06",
                "hsn_or_sac": "6109",
                "description": "Cotton tees",
                "taxable_value": "1000.00",
                "cgst": "25.00",
                "sgst": "25.00",
                "igst": "0.00",
                "total_amount": "1200.00",
                "confidence": "0.95",
                "founder_approved": False,
            }
        )
        self.assertEqual(r_bad.status_code, 422, r_bad.text)
        bad_codes = {e["code"] for e in r_bad.json()["bill"]["exceptions"]}
        self.assertIn("BILL_ARITHMETIC_MISMATCH", bad_codes)

        r_prep = self.client.post(
            "/api/v1/filing/prepare/122026",
            headers=self.headers,
            json={"as_of_date": "2027-01-05"},
        )
        self.assertEqual(r_prep.status_code, 422, r_prep.text)
        body = r_prep.json()
        self.assertEqual(body["safe_end_state"], "needs_review")
        self.assertNotIn("Verified Cleanly", body["plain_english_summary"])
        self.assertTrue(body["excluded_bill_notes"])
        note_blob = "\n".join(body["excluded_bill_notes"])
        self.assertIn("Broken Vendor Pvt Ltd", note_blob)
        self.assertIn("BAD/1", note_blob)
        self.assertIn("Rs 1,200.00", note_blob)
        self.assertIn("Open To-Do to finish it.", note_blob)
        self.assertNotIn("BILL_ARITHMETIC_MISMATCH", note_blob)
        self.assertNotIn("BAD-BILL-1", note_blob)
        self.assertNotIn("GOOD-BILL-1", note_blob)
        self.assertIn("BILL_EXCLUDED_FROM_FILING", {e["code"] for e in body["exceptions"]})

        r_tally = self.client.post(
            "/api/v1/export/ca-pack",
            headers=self.headers,
            json={
                "export_format": "tally_xml",
                "use_workspace_books": True,
                "return_period": "122026",
                "brand_gstin": BRAND_GSTIN,
            },
        )
        self.assertEqual(r_tally.status_code, 200, r_tally.text)
        tally_body = r_tally.json()
        self.assertTrue(tally_body["excluded_bill_notes"])
        self.assertIn("BAD-BILL-1", "\n".join(tally_body["excluded_bill_notes"]))
        self.assertIn("<TALLYMESSAGE", tally_body["content"])
        self.assertIn("Good Vendor Pvt Ltd", tally_body["content"])
        self.assertNotIn("Broken Vendor Pvt Ltd", tally_body["content"])

        r_pack = self.client.get(
            "/api/v1/export/ca-audit-pack/122026",
            headers=self.headers,
            params={"as_of_date": "2027-01-05", "format": "json"},
        )
        self.assertEqual(r_pack.status_code, 200, r_pack.text)
        pack_body = r_pack.json()
        self.assertEqual(pack_body["safe_end_state"], "needs_review")
        self.assertIs(pack_body["filing_ready"], False)
        self.assertTrue(pack_body["warnings"])
        self.assertIn("Broken Vendor Pvt Ltd", "\n".join(pack_body["warnings"]))
        self.assertIn("BAD/1", "\n".join(pack_body["warnings"]))

        r_zip = self.client.get(
            "/api/v1/export/ca-audit-pack/122026",
            headers=self.headers,
            params={"as_of_date": "2027-01-05"},
        )
        self.assertEqual(r_zip.status_code, 200, r_zip.text)
        self.assertEqual(r_zip.headers.get("x-lemon-safe-end-state"), "needs_review")

    def test_mistyped_customer_gstin_treated_as_b2cs_without_hard_block(self) -> None:
        rows = [
            _order_row("#1", 3, "1050.00", "50.00"),
            _order_row(
                "#2",
                4,
                "2100.00",
                "100.00",
                notes="GSTIN: 27AABCF1234C1Z9",
            ),
        ]
        ship = _ship_csv(
            [
                {"Channel Order ID": "#1", "AWB Code": "AWB1", "Order Total": "1050.00"},
                {"Channel Order ID": "#2", "AWB Code": "AWB2", "Order Total": "2100.00"},
            ]
        )
        rzp = _rzp_csv(
            [
                {
                    "entity_id": "pay_1",
                    "order_receipt": "#1",
                    "amount": "1050.00",
                    "settlement_utr": "UTR1",
                },
                {
                    "entity_id": "pay_2",
                    "order_receipt": "#2",
                    "amount": "2100.00",
                    "settlement_utr": "UTR2",
                },
            ]
        )
        r_sales = self._save_sales(_shopify_csv(rows), ship, rzp)
        self.assertEqual(r_sales.status_code, 200, r_sales.text)

        r_prep = self.client.post(
            "/api/v1/filing/prepare/122026",
            headers=self.headers,
            json={"as_of_date": "2027-01-05"},
        )
        self.assertEqual(r_prep.status_code, 422, r_prep.text)
        body = r_prep.json()
        self.assertEqual(body["safe_end_state"], "needs_review")
        self.assertNotIn("Verified Cleanly", body["plain_english_summary"])
        codes = {e["code"] for e in body["exceptions"]}
        self.assertIn("INVALID_BUYER_GSTIN_TREATED_B2CS", codes)
        self.assertNotIn("INVALID_OUTWARD_RECIPIENT_GSTIN", codes)
        self.assertTrue(body["gstr1_valid"])
        self.assertTrue(body["gstr3b_valid"])
        self.assertEqual(body["orders_total_count"], 2)
        self.assertEqual(body["orders_included_count"], 2)
        gstr1 = body["gstr1_payload"]
        self.assertFalse(
            any(
                "27AABCF1234C1Z9" in json.dumps(group)
                for group in gstr1.get("b2b", [])
            )
        )
        self.assertFalse(gstr1.get("b2b"))
        b2cs_blob = json.dumps(gstr1.get("b2cs", []))
        self.assertIn("3000.00", b2cs_blob)
        self.assertIn("75.00", b2cs_blob)

    def test_sample_brand_mistyped_gstin_is_not_hard_blocked(self) -> None:
        r_seed = self.client.post(
            "/api/v1/workspace/seed-sample", headers=self.headers
        )
        self.assertEqual(r_seed.status_code, 200, r_seed.text)
        r_prep = self.client.post(
            "/api/v1/filing/prepare/122026",
            headers=self.headers,
            json={"as_of_date": "2027-01-05"},
        )
        self.assertIn(r_prep.status_code, (200, 422), r_prep.text)
        body = r_prep.json()
        self.assertNotEqual(body["safe_end_state"], "hard_integrity_block")
        self.assertEqual(body["safe_end_state"], "needs_review")
        self.assertTrue(body["gstr1_valid"])
        self.assertTrue(body["gstr3b_valid"])
        codes = {e["code"] for e in body["exceptions"]}
        self.assertIn("INVALID_BUYER_GSTIN_TREATED_B2CS", codes)
        self.assertNotIn("INVALID_OUTWARD_RECIPIENT_GSTIN", codes)
        self.assertNotIn("Verified Cleanly", body["plain_english_summary"])

    def test_bill_ai_extraction_fields_and_actual_model_name(self) -> None:
        for key in (
            "reverse_charge_printed",
            "round_off",
            "other_charges",
            "buyer_gstin_on_bill",
        ):
            self.assertIn(key, GEMINI_BILL_SYSTEM_PROMPT)

        with tempfile.TemporaryDirectory() as tmp:
            ledger_file = Path(tmp) / "cost.jsonl"
            gw = AIGateway(
                ledger_path=ledger_file,
                offline_mode=False,
                env_path=Path(tmp) / ".env.missing",
            )
            gw.api_key = "dummy-test-key-only"
            gw.model = "gemini-helium"
            fake_payload = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "is_gst_purchase_invoice": True,
                                            "document_type": "gst_purchase_invoice",
                                            "buyer_name": "Audit Brand",
                                            "buyer_gstin": BRAND_GSTIN,
                                            "vendor_name": "Shree Ganesh Packaging Works",
                                            "vendor_gstin": "27AABCP3322K1ZI",
                                            "invoice_no": "SGP/2627/1201",
                                            "invoice_date": "2026-12-13",
                                            "place_of_supply": "MH",
                                            "hsn_or_sac": "481910",
                                            "description": "Corrugated Boxes",
                                            "currency": "INR",
                                            "taxable_value": "1000.00",
                                            "cgst": "25.00",
                                            "sgst": "25.00",
                                            "igst": "0.00",
                                            "other_charges": "10.00",
                                            "round_off": "-0.41",
                                            "total_amount": "1059.59",
                                            "reverse_charge_printed": True,
                                            "buyer_gstin_on_bill": False,
                                            "confidence": "0.94",
                                        }
                                    )
                                }
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 200},
            }
            mock_resp = httpx.Response(
                200,
                json=fake_payload,
                request=httpx.Request("POST", "https://example.invalid"),
            )
            with patch("httpx.Client.post", return_value=mock_resp):
                draft = extract_purchase_bill(
                    file_bytes=b"\x89PNG\r\n\x1a\nimg",
                    mime_type="image/png",
                    filename="packaging.png",
                    source="whatsapp_photo",
                    brand_gstin=BRAND_GSTIN,
                    gateway=gw,
                )
            self.assertEqual(draft.reverse_charge_printed, True)
            self.assertEqual(draft.round_off, Decimal("-0.41"))
            self.assertEqual(draft.other_charges, Decimal("10.00"))
            self.assertEqual(draft.buyer_gstin_on_bill, False)
            self.assertIn("gemini-helium", draft.extractor_mode)
            self.assertNotIn("2.5", draft.extractor_mode)

    def test_real_fx_lookup_on_bill_upload(self) -> None:
        fake_quote = FxRateQuote(
            rate=Decimal("92.50"),
            requested_date=date(2026, 12, 9),
            effective_date=date(2026, 12, 9),
            source_label="ECB Daily Reference Rate (Rule 34(2) GAAP)",
            is_live_reference=True,
        )
        text = "\n".join(
            [
                "Tax Invoice",
                "Vendor: OpenAI LLC",
                "Buyer: Audit Brand",
                f"Buyer GSTIN: {BRAND_GSTIN}",
                "Invoice No: OAI-FX-1",
                "Invoice Date: 2026-12-09",
                "Description: API credits",
                "Currency: USD",
                "USD Amount: 10.00",
                "Total: $10.00",
            ]
        )
        with patch(
            "src.api.routers.bills.lookup_usd_inr_rate", return_value=fake_quote
        ) as mocked_fx:
            r_upload = self.client.post(
                "/api/v1/bills/upload",
                headers=self.headers,
                files={"file": ("openai.txt", text.encode("utf-8"), "text/plain")},
                data={
                    "brand_state": "MH",
                    "brand_gstin": BRAND_GSTIN,
                    "save_to_workspace": "true",
                },
            )
        self.assertIn(r_upload.status_code, (200, 422), r_upload.text)
        mocked_fx.assert_called_once_with(date(2026, 12, 9), currency="USD")
        saved = self.store.get_saved_drafts()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].fx_rate, Decimal("92.50"))
        self.assertNotEqual(saved[0].fx_rate, Decimal("85.00"))
        self.assertEqual(saved[0].taxable_value, Decimal("925.00"))
        self.assertEqual(saved[0].total_amount, Decimal("925.00"))
        self.assertIn("Rule 34(2)", saved[0].fx_rate_source)
        self.assertEqual(saved[0].fx_rate_date, date(2026, 12, 9))

    def test_inbox_full_bill_fields_choices_and_ui_wiring(self) -> None:
        r_bad = self._save_bill(
            {
                "bill_id": "EDIT-BILL-1",
                "source": "pdf_digital",
                "vendor_name": "Edit Vendor Pvt Ltd",
                "vendor_gstin": _mk_gstin("27"),
                "invoice_no": "EV/1",
                "invoice_date": "2026-12-06",
                "hsn_or_sac": "6109",
                "description": "Cotton tees",
                "taxable_value": "1000.00",
                "cgst": "25.00",
                "sgst": "25.00",
                "total_amount": "1200.00",
                "confidence": "0.95",
            }
        )
        self.assertEqual(r_bad.status_code, 422, r_bad.text)
        inbox = self.client.get("/api/v1/founder/inbox", headers=self.headers).json()
        item = next(it for it in inbox["items"] if it["id"] == "bill-EDIT-BILL-1")
        fields = item["action_payload"]["bill_fields"]
        expected_fields = {
            "vendor_name",
            "vendor_gstin",
            "invoice_no",
            "invoice_date",
            "place_of_supply",
            "hsn_or_sac",
            "description",
            "currency",
            "usd_amount",
            "fx_rate",
            "taxable_value",
            "cgst",
            "sgst",
            "igst",
            "other_charges",
            "round_off",
            "total_amount",
            "founder_category",
            "rcm_choice",
            "claim_credit",
            "buyer_gstin_on_bill",
        }
        self.assertEqual(set(fields), expected_fields)
        self.assertTrue(item["action_payload"]["choices"])
        self.assertEqual(item["action_payload"]["choices"][0]["label"], "The extra ₹150.00 has no GST")

        todo_source = (
            ROOT / "frontend" / "src" / "pages" / "TodoInboxPage.tsx"
        ).read_text(encoding="utf-8")
        bill_form_source = (
            ROOT / "frontend" / "src" / "components" / "BillEditForm.tsx"
        ).read_text(encoding="utf-8")
        combined_todo_source = f"{todo_source}\n{bill_form_source}"
        self.assertIn("bill_fields", todo_source)
        self.assertIn("choices", todo_source)
        self.assertIn("/api/v1/workspace/bills/", todo_source)
        self.assertIn("edit_bill", todo_source)
        self.assertIn("BillEditForm", todo_source)
        for field in expected_fields:
            self.assertIn(field, combined_todo_source, f"TodoInboxPage missing input for {field}")

        filing_source = (
            ROOT / "frontend" / "src" / "pages" / "MonthlyFilingTab.tsx"
        ).read_text(encoding="utf-8")
        for token in (
            "orders_total_count",
            "orders_included_count",
            "orders_excluded_reasons",
            "excluded_bill_notes",
            "orders are in this return",
            "safe_end_state === 'auto_verified'",
        ):
            self.assertIn(token, filing_source, token)


if __name__ == "__main__":
    unittest.main()
