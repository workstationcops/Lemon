"""Unit and API tests for Founder-First Plain-English OS endpoints (/api/v1/founder/inbox & /assist)."""

from __future__ import annotations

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
from src.ai.fx_rates import FxRateQuote
from src.ai.gmail_connector import ComposioGmailClient
from src.api.main import app, set_gmail_client, set_workspace_store
from src.db.store import WorkspaceStore

ROOT = Path(__file__).resolve().parents[1]


setUpModule = hold_december_2026


class TestFounderUXAPI(unittest.TestCase):
    def test_inbox_onboarding_then_sample_and_sole_prop_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "founder_inbox.db")
            set_workspace_store(store)
            try:
                client = TestClient(app)

                # 1. Empty workspace requires onboarding
                r_empty = client.get("/api/v1/founder/inbox")
                self.assertEqual(r_empty.status_code, 200)
                empty_data = r_empty.json()
                self.assertTrue(empty_data["needs_onboarding"])
                self.assertEqual(empty_data["snapshot"]["pending_count"], 0)

                # 2. Updating brand profile as Sole Proprietorship clears onboarding & hides ROC items
                r_prof = client.post(
                    "/api/v1/workspace/profile",
                    json={
                        "brand_name": "Kora Cotton Studio",
                        "brand_state": "KA",
                        "brand_gstin": "",
                        "entity_type": "proprietorship",
                        "prior_fy_turnover_inr": "1200000.00",
                    },
                )
                self.assertEqual(r_prof.status_code, 200)

                r_after_prof = client.get("/api/v1/founder/inbox")
                self.assertEqual(r_after_prof.status_code, 200)
                after_data = r_after_prof.json()
                self.assertFalse(after_data["needs_onboarding"])
                for item in after_data["items"]:
                    self.assertNotEqual(item["action_kind"], "open_roc")

                # 3. Seeding sample clothing brand surfaces approvals, COD recovery & WhatsApp nudges
                r_seed = client.post("/api/v1/workspace/seed-sample")
                self.assertEqual(r_seed.status_code, 200)

                r_seeded = client.get("/api/v1/founder/inbox")
                self.assertEqual(r_seeded.status_code, 200)
                seeded = r_seeded.json()
                self.assertFalse(seeded["needs_onboarding"])
                self.assertGreaterEqual(seeded["snapshot"]["pending_count"], 5)
                self.assertEqual(seeded["snapshot"]["money_in_inr"], "7524.41")
                kinds = {it["action_kind"] for it in seeded["items"]}
                self.assertIn("fix_bill_field", kinds)
                self.assertIn("acknowledge_blocked", kinds)
                self.assertIn("copy_whatsapp", kinds)
                self.assertIn("review_cod", kinds)

                # Ensure every item separates plain copy from CA technical details
                for it in seeded["items"]:
                    self.assertNotIn("F0", it["title"])
                    self.assertNotIn("17(5)", it["title"])

                # Smudged BILL-06 must expose editable invoice_no field, leave approvals, and trigger 2B nudge
                bill06 = next(it for it in seeded["items"] if it["id"] == "bill-BILL-06")
                self.assertEqual(bill06["action_kind"], "fix_bill_field")
                self.assertEqual(bill06["action_payload"]["missing_field"], "invoice_no")
                seeded_approvals = sum(1 for it in seeded["items"] if it["category"] == "approval")
                r_fix = client.post(
                    "/api/v1/workspace/bills/BILL-06/approve",
                    json={"founder_approved": True, "invoice_no": "SGP/2627/089"},
                )
                self.assertEqual(r_fix.status_code, 200)
                r_after_fix = client.get("/api/v1/founder/inbox")
                self.assertEqual(r_after_fix.status_code, 200)
                after_fix = r_after_fix.json()
                self.assertFalse(any(it["id"] == "bill-BILL-06" for it in after_fix["items"]))
                after_approvals = sum(1 for it in after_fix["items"] if it["category"] == "approval")
                self.assertLess(after_approvals, seeded_approvals)

                # Approving BILL-05 drops total pending_count cleanly
                r_ack = client.post(
                    "/api/v1/workspace/bills/BILL-05/approve",
                    json={"founder_approved": True},
                )
                self.assertEqual(r_ack.status_code, 200)
                after_ack = client.get("/api/v1/founder/inbox").json()
                self.assertLess(
                    after_ack["snapshot"]["pending_count"],
                    after_fix["snapshot"]["pending_count"],
                )
            finally:
                set_workspace_store(None)

    def test_founder_assist_deterministic_intents_and_policy_121(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "founder_assist.db")
            set_workspace_store(store)
            try:
                client = TestClient(app)
                client.post("/api/v1/workspace/seed-sample")

                # 1. Price & Discount Cliff Check
                r_price = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Will 15% off on a ₹2,999 jacket cause a GST trap?"},
                )
                self.assertEqual(r_price.status_code, 200)
                price_data = r_price.json()
                self.assertEqual(price_data["card_type"], "price_check")
                self.assertTrue(price_data["card_data"]["coupon_cliff"])
                self.assertEqual(price_data["card_data"]["over_tax_risk"], "267.46")

                # 2. Foreign USD SaaS Check (offline example rate for deterministic test)
                r_rcm = None
                with patch(
                    "src.api.routers.founder.lookup_usd_inr_rate",
                    return_value=FxRateQuote(
                        rate=Decimal("85.00"),
                        requested_date=date(2026, 12, 23),
                        effective_date=date(2026, 12, 23),
                        source_label="Offline fallback placeholder",
                        is_live_reference=False,
                    ),
                ):
                    r_rcm = client.post(
                        "/api/v1/founder/assist",
                        json={"question": "Check my $39 Shopify USD bill"},
                    )
                self.assertEqual(r_rcm.status_code, 200)
                rcm_data = r_rcm.json()
                self.assertEqual(rcm_data["card_type"], "rcm_check")
                self.assertEqual(rcm_data["card_data"]["rcm_igst_18"], "596.70")
                self.assertEqual(rcm_data["card_data"]["fx_rate"], "85.00")
                self.assertIs(rcm_data["card_data"]["fx_is_live"], False)
                self.assertIn("example rate", rcm_data["reply"])

                # 3. HSN Product Lookup by everyday name
                r_hsn = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "What is the GST rate on bath soap?"},
                )
                self.assertEqual(r_hsn.status_code, 200)
                hsn_data = r_hsn.json()
                self.assertEqual(hsn_data["card_type"], "hsn_lookup")
                self.assertGreaterEqual(len(hsn_data["card_data"]["entries"]), 1)

                # 4. CA Pack shortcut
                r_ca = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Send clean files to my CA"},
                )
                self.assertEqual(r_ca.status_code, 200)
                self.assertEqual(r_ca.json()["card_type"], "ca_pack")

                # 5. Grounded SQLite workspace fallback
                r_ws = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "What needs my approval right now?"},
                )
                self.assertEqual(r_ws.status_code, 200)
                self.assertEqual(r_ws.json()["card_type"], "pending_approvals")
                self.assertEqual(r_ws.json()["pending_approval_count"], 3)
            finally:
                set_workspace_store(None)

        # Shopify Policy 1.2.1 isolation check on the new React component
        shopify_tsx = ROOT / "frontend" / "src" / "features" / "setup" / "ShopifyConnectSection.tsx"
        self.assertTrue(shopify_tsx.exists())
        self.assertNotIn("razorpay", shopify_tsx.read_text(encoding="utf-8").lower())

    def test_real_profile_has_zero_sample_leaks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "real_clean.db")
            set_workspace_store(store)
            set_gmail_client(ComposioGmailClient(api_key="", auth_config_id=""))
            try:
                client = TestClient(app)
                r_prof = client.post(
                    "/api/v1/workspace/profile",
                    json={
                        "brand_name": "Kora Crafts",
                        "brand_state": "KA",
                        "brand_gstin": "",
                        "entity_type": "proprietorship",
                        "prior_fy_turnover_inr": "1200000.00",
                    },
                )
                self.assertEqual(r_prof.status_code, 200)

                # 1. Inbox must have 0 bills, no Meta/TDS deadlines, and no sample hints
                inbox = client.get("/api/v1/founder/inbox").json()
                self.assertFalse(inbox["needs_onboarding"])
                self.assertFalse(inbox["snapshot"]["seeded"])
                self.assertEqual(inbox["snapshot"]["total_bills"], 0)
                self.assertEqual(inbox["snapshot"]["pending_count"], 0)
                for item in inbox["items"]:
                    self.assertNotIn("Meta", item["title"])
                    self.assertNotIn("TDS", item["title"])
                    self.assertNotIn("ROC", item["action_kind"])
                    self.assertNotIn("SGP/2627/089", str(item["action_payload"]))
                    if item["category"] == "deadline":
                        self.assertNotIn("F09", item["plain_reason"])
                        self.assertNotIn("Shopify", item["plain_reason"])

                # 2. CA pack export in workspace mode must fail cleanly (422) rather than export sample bills
                r_ca_empty = client.post(
                    "/api/v1/export/ca-pack",
                    json={"export_format": "tally_xml", "use_workspace_books": True},
                )
                self.assertEqual(r_ca_empty.status_code, 422)

                # 3. Assist "Send clean files to my CA" must report has_books=False
                r_assist = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Send clean files to my CA"},
                )
                self.assertEqual(r_assist.status_code, 200)
                assist = r_assist.json()
                self.assertEqual(assist["card_type"], "ca_pack")
                self.assertFalse(assist["card_data"]["has_books"])

                # 4. Assist Gmail & empty books prompts must be clean and routed
                r_gmail = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "fetch it from my gmail"},
                )
                self.assertEqual(r_gmail.status_code, 200)
                self.assertEqual(r_gmail.json()["card_type"], "gmail_connect")

                r_empty_inv = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "fetch my purchase and sales invoices"},
                )
                self.assertEqual(r_empty_inv.status_code, 200)
                self.assertNotIn("Load Sample Brand Workspace", r_empty_inv.json()["reply"])

                # 5. Saving a real bill must NOT flip seeded=True, and DELETE removes it cleanly
                r_save = client.post(
                    "/api/v1/workspace/bills/save",
                    json={
                        "draft": {
                            "bill_id": "REAL-BILL-01",
                            "vendor_name": "Kaveri Mill Pvt Ltd",
                            "vendor_gstin": "29AABCK1234F1Z5",
                            "invoice_no": "KM/26/001",
                            "invoice_date": "2026-12-10",
                            "place_of_supply": "KA",
                            "hsn_or_sac": "520811",
                            "description": "Cotton fabric",
                            "taxable_value": "1000.00",
                            "cgst": "25.00",
                            "sgst": "25.00",
                            "igst": "0.00",
                            "total_amount": "1050.00",
                            "founder_approved": True,
                        }
                    },
                )
                self.assertIn(r_save.status_code, (200, 422))
                ws_after_save = client.get("/api/v1/workspace/state").json()
                self.assertEqual(ws_after_save["total_bills"], 1)
                self.assertFalse(ws_after_save["seeded"])
                inbox_after_save = client.get("/api/v1/founder/inbox").json()
                self.assertFalse(inbox_after_save["snapshot"]["seeded"])

                r_del = client.delete("/api/v1/workspace/bills/REAL-BILL-01")
                self.assertEqual(r_del.status_code, 200)
                ws_after_del = client.get("/api/v1/workspace/state").json()
                self.assertEqual(ws_after_del["total_bills"], 0)
                self.assertEqual(ws_after_del["brand_profile"]["brand_name"], "Kora Crafts")
                self.assertFalse(ws_after_del["seeded"])
            finally:
                set_gmail_client(None)
                set_workspace_store(None)

    def test_founder_assist_syncs_connected_gmail_directly(self) -> None:
        invoice_bytes = "\n".join(
            [
                "Vendor: Shree Ganesh Packaging Works",
                "Vendor GSTIN: 27AABCP3322K1ZI",
                "Buyer GSTIN: 29AABCK1234F1ZV",
                "Invoice No: SGP/2627/995",
                "Invoice Date: 2026-12-14",
                "HSN: 481910",
                "Description: D2C Corrugated Mailer Boxes",
                "Taxable Value: 10000.00",
                "CGST: 250.00",
                "SGST: 250.00",
                "Total: 10500.00",
            ]
        ).encode("utf-8")
        captured_queries: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "temp.abc123.r2.cloudflarestorage.com":
                return httpx.Response(200, content=invoice_bytes)
            path = request.url.path
            if path == "/api/v3.1/connected_accounts":
                return httpx.Response(
                    200,
                    json={
                        "items": [
                            {
                                "id": "ca_assist_1",
                                "status": "ACTIVE",
                                "alias": "Accounts-Gmail",
                                "toolkit": {"slug": "gmail"},
                            }
                        ]
                    },
                )
            if path == "/api/v3.1/tools/execute/GMAIL_FETCH_EMAILS":
                body = json.loads(request.content.decode("utf-8"))
                captured_queries.append(str(body.get("arguments", {}).get("query", "")))
                return httpx.Response(
                    200,
                    json={
                        "successful": True,
                        "data": {
                            "messages": [
                                {
                                    "messageId": "msg-assist-01",
                                    "sender": "billing@ganeshpack.in",
                                    "subject": "Invoice SGP/2627/995",
                                    "messageTimestamp": "2026-12-14T10:00:00Z",
                                    "attachmentList": [
                                        {
                                            "attachmentId": "att-assist-01",
                                            "filename": "bill.txt",
                                            "mimeType": "text/plain",
                                        }
                                    ],
                                }
                            ]
                        },
                    },
                )
            if path == "/api/v3.1/tools/execute/GMAIL_GET_ATTACHMENT":
                return httpx.Response(
                    200,
                    json={
                        "successful": True,
                        "data": {
                            "file": {
                                "name": "bill.txt",
                                "mimetype": "text/plain",
                                "s3url": "https://temp.abc123.r2.cloudflarestorage.com/att/bill.txt",
                            }
                        },
                    },
                )
            return httpx.Response(404, json={})

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "assist_gmail_sync.db")
            set_workspace_store(store)
            set_gmail_client(
                ComposioGmailClient(
                    api_key="test_key",
                    transport=httpx.MockTransport(handler),
                )
            )
            try:
                client = TestClient(app)
                r_prof = client.post(
                    "/api/v1/workspace/profile",
                    json={
                        "brand_name": "Kora Crafts",
                        "brand_state": "KA",
                        "brand_gstin": "29AABCK1234F1ZV",
                        "entity_type": "llp",
                        "prior_fy_turnover_inr": "1200000.00",
                    },
                )
                self.assertEqual(r_prof.status_code, 200)

                r_sync = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "fetch my invoices from gmail"},
                )
                self.assertEqual(r_sync.status_code, 200)
                d_sync = r_sync.json()
                self.assertEqual(d_sync["card_type"], "gmail_sync_result")
                self.assertEqual(d_sync["card_data"]["imported_count"], 1)
                self.assertEqual(d_sync["card_data"]["emails_scanned"], 1)
                self.assertEqual(client.get("/api/v1/workspace/state").json()["total_bills"], 1)

                r_search = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "search amazon invoices in gmail last 90 days"},
                )
                self.assertEqual(r_search.status_code, 200)
                self.assertEqual(r_search.json()["card_type"], "gmail_sync_result")
                self.assertGreaterEqual(len(captured_queries), 2)
                self.assertIn("newer_than:90d", captured_queries[-1])
                self.assertIn("amazon", captured_queries[-1].lower())

                r_conn = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "connect another gmail"},
                )
                self.assertEqual(r_conn.status_code, 200)
                self.assertEqual(r_conn.json()["card_type"], "gmail_connect")
            finally:
                set_gmail_client(None)
                set_workspace_store(None)

    def test_sse_stream_cleanup_honest_pdf_labels_and_firm_deadlines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "stream_cleanup.db")
            set_workspace_store(store)
            set_gmail_client(ComposioGmailClient(api_key="", auth_config_id=""))
            try:
                client = TestClient(app)
                client.post(
                    "/api/v1/workspace/profile",
                    json={
                        "brand_name": "SOTBY LLP",
                        "brand_state": "MH",
                        "brand_gstin": "27AGBFS4205J1ZZ",
                        "entity_type": "llp",
                        "prior_fy_turnover_inr": "1200000.00",
                    },
                )

                # Save 1 failed zero-value import and 1 digital PDF missing invoice_no
                client.post(
                    "/api/v1/workspace/bills/save",
                    json={
                        "draft": {
                            "bill_id": "GMAIL-FAIL-01",
                            "source": "gmail_sync",
                            "filename": "slice_statement.pdf",
                            "extractor_mode": "gemini_error_fallback",
                            "total_amount": "0.00",
                        }
                    },
                )
                client.post(
                    "/api/v1/workspace/bills/save",
                    json={
                        "draft": {
                            "bill_id": "GMAIL-DIG-01",
                            "source": "pdf_digital",
                            "filename": "zoho_bill.pdf",
                            "vendor_name": "Zoho Technologies Pvt Ltd",
                            "vendor_gstin": "27AAACC1234D1Z5",
                            "invoice_no": "",
                            "taxable_value": "1000.00",
                            "cgst": "90.00",
                            "sgst": "90.00",
                            "total_amount": "1180.00",
                        }
                    },
                )

                inbox = client.get("/api/v1/founder/inbox").json()
                dig_item = next(it for it in inbox["items"] if it["id"] == "bill-GMAIL-DIG-01")
                self.assertIn("Missing invoice number", dig_item["title"])
                self.assertNotIn("blurry", dig_item["title"].lower())
                self.assertNotIn("blurry", dig_item["plain_reason"].lower())

                deadlines = [it for it in inbox["items"] if it["category"] == "deadline"]
                self.assertGreaterEqual(len(deadlines), 1)
                for dl in deadlines:
                    # The founder knows their own company. It is named in the details for the CA.
                    self.assertNotIn("SOTBY LLP", dl["plain_reason"])
                    self.assertIn("SOTBY LLP", dl["ca_technical_details"])
                    self.assertNotEqual(dl["action_kind"], "open_setup")

                # Clean failed imports removes GMAIL-FAIL-01 cleanly and keeps GMAIL-DIG-01
                r_clean = client.post("/api/v1/workspace/bills/cleanup-invalid")
                self.assertEqual(r_clean.status_code, 200)
                self.assertEqual(r_clean.json()["removed_count"], 1)
                ws = r_clean.json()["workspace"]
                self.assertEqual(ws["total_bills"], 1)
                self.assertEqual(ws["pending_bills"][0]["bill_id"], "GMAIL-DIG-01")

                # SSE stream emits step events + final result event
                r_stream = client.post(
                    "/api/v1/founder/assist/stream",
                    json={"question": "What needs my approval right now?"},
                )
                self.assertEqual(r_stream.status_code, 200)
                self.assertIn("text/event-stream", r_stream.headers.get("content-type", ""))
                events = [
                    json.loads(line[5:].strip())
                    for line in r_stream.text.splitlines()
                    if line.strip().startswith("data:")
                ]
                step_evts = [e for e in events if e.get("type") == "step"]
                res_evts = [e for e in events if e.get("type") == "result"]
                self.assertGreaterEqual(len(step_evts), 2)
                self.assertEqual(len(res_evts), 1)
                self.assertEqual(res_evts[0]["data"]["card_type"], "pending_approvals")
            finally:
                set_gmail_client(None)
                set_workspace_store(None)


if __name__ == "__main__":
    unittest.main()
