"""Unit and API tests for Feature F06: Local SQLite Persistence & Grounded Founder Chat."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.ai.founder_chat import answer_founder_question, format_inr
from src.ai.gateway import AIGateway, AIGatewayResponse
from src.api.main import _build_initial_sample_drafts, app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.ingest.gstr2b_json import load_sample_gstr2b_json
from src.ingest.razorpay_csv import parse_razorpay_settlement_csv
from src.ingest.shiprocket_csv import parse_shiprocket_csv
from src.ingest.shopify_csv import parse_shopify_orders
from src.schema import (
    BrandProfile,
    ExpenseCategory,
    PurchaseBillDraft,
    SafeEndState,
    WorkspaceBillApproveRequest,
)

SAMPLE_DIR = Path(__file__).resolve().parents[1] / "datasets" / "sample_d2c_month"


def _seed_store(store: WorkspaceStore) -> None:
    recon_dt = date(2026, 12, 14)
    shopify_csv = (SAMPLE_DIR / "shopify_orders.csv").read_text(encoding="utf-8")
    shiprocket_csv = (SAMPLE_DIR / "shiprocket_shipments.csv").read_text(encoding="utf-8")
    razorpay_csv = (SAMPLE_DIR / "razorpay_settlements.csv").read_text(encoding="utf-8")
    sales_summary = reconcile_d2c_sales(
        orders=parse_shopify_orders(shopify_csv, default_date=recon_dt),
        shipments=parse_shiprocket_csv(shiprocket_csv, default_date=recon_dt),
        settlements=parse_razorpay_settlement_csv(razorpay_csv, default_date=recon_dt),
        seller_state="MH",
        recon_date=recon_dt,
    )
    store.seed_workspace(
        brand_profile=BrandProfile(),
        bills=_build_initial_sample_drafts("27AABCL1234C1Z4"),
        sales_summary=sales_summary,
        sales_recon_date=recon_dt,
        gstr2b_json=load_sample_gstr2b_json(),
        booking_date=recon_dt,
    )


setUpModule = hold_december_2026


class TestF06SQLiteAndChat(unittest.TestCase):
    def test_persistence_across_store_reopen_and_approval_unlocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "lemon_test.db"
            store1 = WorkspaceStore(db_path)
            _seed_store(store1)
            initial = store1.get_workspace_state()
            self.assertTrue(initial.seeded)
            self.assertEqual(initial.total_bills, 6)
            self.assertEqual(initial.auto_verified_bills_count, 3)
            self.assertEqual(initial.pending_approval_count, 3)
            self.assertEqual(initial.verified_goods_itc, Decimal("4000.00"))
            self.assertEqual(initial.verified_services_itc, Decimal("7830.00"))
            self.assertTrue(initial.books_balanced)

            # Reopen fresh store pointing at same SQLite file
            store2 = WorkspaceStore(db_path)
            reloaded = store2.get_workspace_state()
            self.assertEqual(reloaded.total_bills, 6)
            self.assertIsNotNone(reloaded.latest_sales_recon)
            self.assertIsNotNone(reloaded.latest_gstr2b_recon)
            self.assertEqual(reloaded.latest_sales_recon.cod_pending_total, Decimal("1499.00"))

            # Fix smudged invoice BILL-06 and approve BILL-04 ($39 Foreign RCM)
            b6_res, _, err6 = store2.approve_or_update_bill(
                "BILL-06",
                WorkspaceBillApproveRequest(invoice_no="SGP/2627/089", founder_approved=True),
            )
            self.assertIsNone(err6)
            self.assertIsNotNone(b6_res)
            self.assertEqual(b6_res.safe_end_state, SafeEndState.AUTO_VERIFIED)

            b4_res, after_state, err4 = store2.approve_or_update_bill(
                "BILL-04",
                WorkspaceBillApproveRequest(fx_rate=Decimal("85.00"), founder_approved=True),
            )
            self.assertIsNone(err4)
            self.assertIsNotNone(b4_res)
            self.assertEqual(b4_res.safe_end_state, SafeEndState.AUTO_VERIFIED)
            self.assertEqual(after_state.verified_goods_itc, Decimal("4600.00"))
            self.assertEqual(after_state.verified_rcm_igst_payable, Decimal("596.70"))
            self.assertEqual(after_state.pending_approval_count, 1)  # BILL-05 restaurant
            self.assertIsNotNone(after_state.latest_gstr2b_recon)
            self.assertEqual(
                after_state.latest_gstr2b_recon.rcm_itc_table_4a3, Decimal("0.00")
            )
            self.assertEqual(
                after_state.latest_gstr2b_recon.rcm_itc_table_4a2, Decimal("596.70")
            )
            # Re-open a third time to prove durability
            store3 = WorkspaceStore(db_path)
            final_ws = store3.get_workspace_state()
            self.assertEqual(final_ws.verified_goods_itc, Decimal("4600.00"))
            self.assertEqual(final_ws.pending_approval_count, 1)
            self.assertTrue(any(ev.action == "bill_approved" for ev in final_ws.audit_events))

    def test_fx_rate_edit_recomputes_inr_and_broken_math_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "fx.db")
            _seed_store(store)

            # Updating FX rate alone on USD bill recalculates taxable_value = 39 * 86 = 3354.00
            res_ok, _, _ = store.approve_or_update_bill(
                "BILL-04",
                WorkspaceBillApproveRequest(fx_rate=Decimal("86.00"), founder_approved=True),
            )
            self.assertIsNotNone(res_ok)
            self.assertEqual(res_ok.safe_end_state, SafeEndState.AUTO_VERIFIED)
            self.assertEqual(res_ok.taxable_value, Decimal("3354.00"))
            self.assertEqual(res_ok.rcm_igst_payable, Decimal("603.72"))

            # Explicitly passing mismatched total_amount must trigger HARD_INTEGRITY_BLOCK
            res_bad, _, _ = store.approve_or_update_bill(
                "BILL-06",
                WorkspaceBillApproveRequest(
                    invoice_no="SGP/2627/089",
                    total_amount=Decimal("9000.00"),
                    founder_approved=True,
                ),
            )
            self.assertIsNotNone(res_bad)
            self.assertEqual(res_bad.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
            self.assertFalse(res_bad.posted_to_ledger)

    def test_non_bypassable_sec17_5_and_smudge_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "guards.db")
            _seed_store(store)

            # Approving BILL-06 WITHOUT fixing '?' MUST remain NEEDS_REVIEW
            b6_smudged, _, _ = store.approve_or_update_bill(
                "BILL-06",
                WorkspaceBillApproveRequest(founder_approved=True),
            )
            self.assertIsNotNone(b6_smudged)
            self.assertEqual(b6_smudged.safe_end_state, SafeEndState.NEEDS_REVIEW)
            self.assertFalse(b6_smudged.posted_to_ledger)

            # Approving BILL-05 restaurant NEVER leaks Sec 17(5) ITC
            b5_res, _, _ = store.approve_or_update_bill(
                "BILL-05",
                WorkspaceBillApproveRequest(founder_approved=True),
            )
            self.assertIsNotNone(b5_res)
            self.assertTrue(b5_res.sec_17_5_blocked)
            self.assertEqual(b5_res.eligible_goods_itc, Decimal("0.00"))
            self.assertEqual(b5_res.eligible_services_itc, Decimal("0.00"))
            self.assertEqual(b5_res.blocked_itc, Decimal("210.00"))

    def test_sql_injection_safety_and_grounded_chat_intents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "chat.db")
            empty_ws = store.get_workspace_state()
            off_gw = AIGateway(offline_mode=True)
            empty_reply = answer_founder_question(empty_ws, "How much credit can I claim?", gateway=off_gw)
            self.assertIn("no saved bills or sales", empty_reply.content)

            # Malicious SQL injection payload in bill_id / vendor_name must stay harmless text
            evil_draft = PurchaseBillDraft(
                bill_id="BILL-SQLI'; DROP TABLE purchase_bills; --",
                vendor_name="Robert'); DROP TABLE audit_events; --",
                vendor_gstin="27AABCP3322K1ZI",
                invoice_no="SQLI/001",
                invoice_date=date(2026, 12, 10),
                hsn_or_sac="481910",
                taxable_value=Decimal("1000.00"),
                cgst=Decimal("25.00"),
                sgst=Decimal("25.00"),
                total_amount=Decimal("1050.00"),
                confidence=Decimal("0.98"),
            )
            saved_res, ws_after_sqli = store.save_purchase_bill(evil_draft)
            self.assertEqual(saved_res.safe_end_state, SafeEndState.AUTO_VERIFIED)
            self.assertEqual(ws_after_sqli.total_bills, 1)

            # Seed cleanly and verify grounded chat intents + Indian Rupee formatter
            self.assertEqual(format_inr(Decimal("123456.78")), "Rs 1,23,456.78")
            _seed_store(store)
            seeded_ws = store.get_workspace_state()

            r_approvals = answer_founder_question(seeded_ws, "What needs my approval right now?", gateway=off_gw)
            self.assertIn("3 bills are waiting", r_approvals.content)

            r_cod = answer_founder_question(seeded_ws, "How much COD cash is stuck with Shiprocket?", gateway=off_gw)
            self.assertIn("1,499.00", r_cod.content)

            r_lunch = answer_founder_question(seeded_ws, "Can I claim GST on our team lunch bill?", gateway=off_gw)
            self.assertIn("Section 17(5)", r_lunch.content)
            self.assertIn("210.00", r_lunch.content)

            r_itc = answer_founder_question(seeded_ws, "How much GST credit can I safely claim?", gateway=off_gw)
            self.assertIn("10,930.00", r_itc.content)

            # Live Gemini mode mocked: success and fail-closed fallback
            live_gw = AIGateway(offline_mode=False, ledger_path=Path(tmp) / "cost.jsonl")
            live_gw.api_key = "dummy-test-key"
            with patch.object(
                live_gw,
                "complete",
                return_value=AIGatewayResponse(
                    text="Your safe Table 4(A)(5) GST credit is Rs 10,930.00.",
                    model="gemini-2.5-flash",
                    prompt_tokens=100,
                    output_tokens=20,
                    cost_inr=0.05,
                    latency_s=0.1,
                    offline=False,
                ),
            ):
                r_live = answer_founder_question(
                    seeded_ws, "How much GST credit is safe?", gateway=live_gw
                )
                self.assertEqual(r_live.mode, "gemini_grounded")
                self.assertIn("10,930.00", r_live.content)

            with patch.object(live_gw, "complete", side_effect=RuntimeError("network timeout")):
                r_fallback = answer_founder_question(
                    seeded_ws, "How much COD cash is stuck?", gateway=live_gw
                )
                self.assertEqual(r_fallback.mode, "deterministic_grounded")
                self.assertIn("1,499.00", r_fallback.content)

    def test_rest_api_roundtrip_and_404_and_ui_escaping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "api.db")
            set_workspace_store(store)
            try:
                client = TestClient(app)

                r_home = client.get("/")
                self.assertEqual(r_home.status_code, 200)
                self.assertIn('id="root"', r_home.text)

                r_seed = client.post("/api/v1/workspace/seed-sample")
                self.assertEqual(r_seed.status_code, 200)
                self.assertEqual(r_seed.json()["pending_approval_count"], 3)

                r_missing = client.post(
                    "/api/v1/workspace/bills/NON-EXISTENT/approve",
                    json={"founder_approved": True},
                )
                self.assertEqual(r_missing.status_code, 404)

                # Smudged approval returns 422 review_draft with full workspace
                r_still_bad = client.post(
                    "/api/v1/workspace/bills/BILL-06/approve",
                    json={"founder_approved": True},
                )
                self.assertEqual(r_still_bad.status_code, 422)
                self.assertEqual(r_still_bad.json()["status"], "review_draft")

                # Fix invoice_no -> 200 auto_verified & persists in /state
                r_fixed = client.post(
                    "/api/v1/workspace/bills/BILL-06/approve",
                    json={"invoice_no": "SGP/2627/089", "founder_approved": True},
                )
                self.assertEqual(r_fixed.status_code, 200)
                self.assertEqual(r_fixed.json()["workspace"]["pending_approval_count"], 2)

                with patch.dict(os.environ, {"LEMON_OFFLINE_MODE": "1"}):
                    r_chat = client.post(
                        "/api/v1/chat/ask",
                        json={"question": "How much GST credit can I safely claim?"},
                    )
                self.assertEqual(r_chat.status_code, 200)
                self.assertIn("10,930.00", r_chat.json()["assistant_message"]["content"])

                r_state = client.get("/api/v1/workspace/state")
                self.assertEqual(r_state.status_code, 200)
                self.assertEqual(r_state.json()["pending_approval_count"], 2)
                self.assertGreaterEqual(len(r_state.json()["chat_messages"]), 3)

                r_reset = client.post("/api/v1/workspace/reset", json={"confirm": True})
                self.assertEqual(r_reset.status_code, 200)
                self.assertFalse(r_reset.json()["seeded"])
                self.assertEqual(r_reset.json()["total_bills"], 0)
            finally:
                set_workspace_store(None)

    def test_qa_regressions_edge_inputs_multipart_chat_and_multi_bills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "qa_reg.db")
            set_workspace_store(store)
            try:
                client = TestClient(app)

                # 1. Whitespace bill_id & invoice_no must NEVER cause HTTP 500
                r_ws = client.post(
                    "/api/v1/workspace/bills/save",
                    json={
                        "draft": {
                            "bill_id": "   ",
                            "vendor_name": "Clean Packaging",
                            "vendor_gstin": "27AABCP3322K1ZI",
                            "invoice_no": "   ",
                            "taxable_value": "1000.00",
                            "cgst": "25.00",
                            "sgst": "25.00",
                            "total_amount": "1050.00",
                        }
                    },
                )
                self.assertEqual(r_ws.status_code, 422)

                # 2. Extreme negative Decimals (-1e300) must return 422, NEVER HTTP 500
                r_neg_save = client.post(
                    "/api/v1/workspace/bills/save",
                    json={"draft": {"bill_id": "NEG-1", "total_amount": "-1e300"}},
                )
                self.assertEqual(r_neg_save.status_code, 422)

                client.post("/api/v1/workspace/seed-sample")
                r_neg_appr = client.post(
                    "/api/v1/workspace/bills/BILL-06/approve",
                    json={"taxable_value": "-1e300", "founder_approved": True},
                )
                self.assertEqual(r_neg_appr.status_code, 422)

                # 3. Whitespace chat/profile must return 422 cleanly
                r_blank_chat = client.post("/api/v1/chat/ask", json={"question": "   "})
                self.assertEqual(r_blank_chat.status_code, 422)
                r_blank_prof = client.post(
                    "/api/v1/workspace/profile", json={"brand_name": "   "}
                )
                self.assertEqual(r_blank_prof.status_code, 422)

                # 4. Add a second Sec 17(5) bill + second Foreign RCM bill -> chat aggregates ALL!
                store.save_purchase_bill(
                    PurchaseBillDraft(
                        bill_id="BILL-07",
                        vendor_name="Cafe Noir",
                        vendor_gstin="27AABCG5544H1ZM",
                        invoice_no="CN/001",
                        invoice_date=date(2026, 12, 11),
                        category_hint=ExpenseCategory.BLOCKED_SEC_17_5,
                        description="Client Dinner",
                        taxable_value=Decimal("10000.00"),
                        cgst=Decimal("250.00"),
                        sgst=Decimal("250.00"),
                        total_amount=Decimal("10500.00"),
                        confidence=Decimal("0.98"),
                    )
                )
                store.save_purchase_bill(
                    PurchaseBillDraft(
                        bill_id="BILL-08",
                        vendor_name="OpenAI Ireland",
                        invoice_no="OAI-999",
                        invoice_date=date(2026, 12, 12),
                        description="AI API Credits",
                        currency="USD",
                        usd_amount=Decimal("20.00"),
                        fx_rate=Decimal("85.00"),
                        taxable_value=Decimal("1700.00"),
                        total_amount=Decimal("1700.00"),
                        confidence=Decimal("0.99"),
                    )
                )
                # Renaming vendor on BLOCKED_SEC_17_5 bill must preserve Sec 17(5) block
                b7_res, ws_multi, _ = store.approve_or_update_bill(
                    "BILL-07",
                    WorkspaceBillApproveRequest(vendor_name="Generic Vendor Co", founder_approved=True),
                )
                self.assertIsNotNone(b7_res)
                self.assertTrue(b7_res.sec_17_5_blocked)

                # 5. Multi-part & "Section 17(5)" chat questions work end-to-end
                off_gw = AIGateway(offline_mode=True)
                r_sec17 = answer_founder_question(ws_multi, "What is Section 17(5)?", gateway=off_gw)
                self.assertIn("710.00", r_sec17.content)
                self.assertIn("Generic Vendor Co", r_sec17.content)

                r_rcm = answer_founder_question(ws_multi, "Explain my Foreign RCM bills", gateway=off_gw)
                self.assertIn("902.70", r_rcm.content)
                self.assertIn("OpenAI Ireland", r_rcm.content)

                r_multi1 = answer_founder_question(
                    ws_multi,
                    "How much COD cash is stuck with Shiprocket and who is holding up my GST?",
                    gateway=off_gw,
                )
                self.assertIn("1,499.00", r_multi1.content)
                self.assertIn("Facebook India", r_multi1.content)

                r_multi2 = answer_founder_question(
                    ws_multi,
                    "How much ITC can I claim and are my Tally books balanced?",
                    gateway=off_gw,
                )
                self.assertIn("10,930.00", r_multi2.content)
                self.assertIn("100% balanced", r_multi2.content)

                # 6. Hallucinated Rupee figure from live LLM fails closed to deterministic answer
                live_gw = AIGateway(offline_mode=False, ledger_path=Path(tmp) / "cost2.jsonl")
                live_gw.api_key = "dummy-test-key"
                with patch.object(
                    live_gw,
                    "complete",
                    return_value=AIGatewayResponse(
                        text="You can claim Rs 88,888.00 right now.",
                        model="gemini-2.5-flash",
                        prompt_tokens=100,
                        output_tokens=15,
                        cost_inr=0.05,
                        latency_s=0.1,
                        offline=False,
                    ),
                ):
                    r_hallucinated = answer_founder_question(
                        ws_multi, "How much GST credit can I claim?", gateway=live_gw
                    )
                    self.assertEqual(r_hallucinated.mode, "deterministic_grounded")
                    self.assertNotIn("88,888.00", r_hallucinated.content)
                    self.assertIn("10,930.00", r_hallucinated.content)
            finally:
                set_workspace_store(None)


if __name__ == "__main__":
    unittest.main()
