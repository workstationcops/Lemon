"""Unit and REST API contract tests for Feature F11 (Banking Recon, 2-GSTP Pod & Policy 1.2.1)."""

from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.ai.banking_feed import BankingFeedClient
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.bank_recon import reconcile_bank_statement
from src.engine.gstp_pod import check_policy_1_2_1_isolation, evaluate_gstp_pod
from src.ingest.bank_csv import load_sample_bank_bundle
from src.schema import (
    BankMatchStatus,
    BankRailType,
    BankReconRequest,
    BankSuspenseResolution,
    BillingRail,
    BillingSurface,
    ExpectedBankFlow,
    GSTPPodRequest,
    PlanTier,
    PodTaskType,
    Policy121CheckRequest,
    SafeEndState,
)


class TestF11BankingAndPod(unittest.TestCase):
    def test_sample_hdfc_recon_suspense_missing_cod_and_clean_resolution(self) -> None:
        b = load_sample_bank_bundle()
        meta = b["bank_meta"]
        expected = [ExpectedBankFlow.model_validate(f) for f in b["expected_flows"]]

        raw_req = BankReconRequest(
            brand_name=b["brand_name"],
            bank_name=meta["bank_name"],
            account_masked=meta["account_masked"],
            rail=BankRailType.CSV_STATEMENT_UPLOAD,
            opening_balance=Decimal(meta["opening_balance"]),
            closing_balance=Decimal(meta["closing_balance"]),
            statement_csv=b["statement_csv"],
            expected_flows=expected,
        )
        res = reconcile_bank_statement(raw_req)
        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(res.books_balanced)
        self.assertEqual(res.rows_processed, 9)
        self.assertEqual(res.matched_count, 8)
        self.assertEqual(res.unmatched_suspense_count, 1)
        self.assertEqual(res.unmatched_suspense_inr, Decimal("4500.00"))
        self.assertEqual(res.missing_expected_credits_count, 1)
        self.assertEqual(res.missing_expected_credits_inr, Decimal("1499.00"))
        self.assertEqual(res.bank_fee_gst_itc_inr, Decimal("18.00"))
        self.assertEqual(res.computed_closing_balance, Decimal("129021.41"))
        dr_tot = sum((p.dr for p in res.trial_balance), Decimal("0.00"))
        cr_tot = sum((p.cr for p in res.trial_balance), Decimal("0.00"))
        self.assertEqual(dr_tot, cr_tot)

        # Resolve BNK-09 personal drawing + BNK-10 Order #1005 COD payout -> 100% AUTO_VERIFIED!
        resolved_csv = (
            b["statement_csv"].strip()
            + "\nBNK-10,2026-12-15,IMPS CR-SHIPROCKET COD REMITTANCE-ORDER #1005,SRUTR2026121501,0.00,1499.00,130520.41\n"
        )
        clean_res = reconcile_bank_statement(
            raw_req.model_copy(
                update={
                    "rail": BankRailType.CORPORATE_CONNECTED_BANKING_WEBHOOK,
                    "closing_balance": Decimal("130520.41"),
                    "statement_csv": resolved_csv,
                    "resolutions": [
                        BankSuspenseResolution(
                            txn_id="BNK-09",
                            classification="owner_drawings",
                            note="Personal UPI withdrawal",
                        )
                    ],
                }
            )
        )
        self.assertEqual(clean_res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(clean_res.books_balanced)
        self.assertEqual(clean_res.matched_count, 10)
        self.assertEqual(clean_res.missing_expected_credits_count, 0)
        self.assertEqual(
            [ln for ln in clean_res.lines if ln.txn_id == "BNK-09"][0].status,
            BankMatchStatus.CLASSIFIED_OWNER_DRAWINGS,
        )

    def test_bank_integrity_guards_and_rbi_aa_block(self) -> None:
        b = load_sample_bank_bundle()
        # 1. RBI AA FIU must hard-block
        aa_blk = reconcile_bank_statement(
            BankReconRequest(
                rail=BankRailType.RBI_ACCOUNT_AGGREGATOR_FIU,
                opening_balance=Decimal("250000.00"),
                statement_csv=b["statement_csv"],
            )
        )
        self.assertEqual(aa_blk.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("RBI_AA_FIU_FORBIDDEN_FOR_SAAS", {e.code for e in aa_blk.exceptions})

        # 2. Tampered running balance must hard-block
        tampered_csv = b["statement_csv"].replace("251951.82", "299999.00")
        bal_blk = reconcile_bank_statement(
            BankReconRequest(
                opening_balance=Decimal("250000.00"),
                statement_csv=tampered_csv,
            )
        )
        self.assertEqual(bal_blk.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("BANK_RUNNING_BALANCE_MISMATCH", {e.code for e in bal_blk.exceptions})

        # 3. BankingFeedClient SSRF & RBI AA host blocking
        bad_client = BankingFeedClient(base_url="https://api.sahamati-aa.org.in")
        mode, _, exs = bad_client.fetch_statement_or_simulate(account_masked="XXXX4821")
        self.assertEqual(mode, "blocked")
        self.assertEqual(exs[0].code, "INVALID_BANKING_PROVIDER_HOST")

        ok_client = BankingFeedClient(base_url="https://api.decentro.tech", offline_mode=True)
        mode2, host2, exs2 = ok_client.fetch_statement_or_simulate(
            account_masked="XXXX4821", execute_live=True
        )
        self.assertEqual(mode2, "offline_corporate_banking_sandbox")
        self.assertEqual(host2, "api.decentro.tech")
        self.assertEqual(exs2[0].code, "LIVE_BANKING_CREDENTIALS_MISSING")

    def test_2gstp_pod_ladder_bench_trap_and_legal_scope_firewall(self) -> None:
        b = load_sample_bank_bundle()
        pod_def = dict(b["pod_default"])

        # 1. Sample 32 brands @ Rs 5,999 with partial pod fill (~17.7% GM) + queue warnings -> NEEDS_REVIEW
        pod_32 = evaluate_gstp_pod(GSTPPodRequest.model_validate(pod_def))
        self.assertEqual(pod_32.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(pod_32.economics.gstp_headcount, 2)
        self.assertEqual(pod_32.economics.loaded_pod_payroll_inr, Decimal("137635.00"))
        self.assertGreater(pod_32.economics.gross_margin_pct, Decimal("15.00"))

        # 2. Clean 55 brands @ Rs 5,999 with empty pending queue -> AUTO_VERIFIED (~47.7% GM!)
        clean_55 = evaluate_gstp_pod(
            GSTPPodRequest(
                standard_tier2_brands=55,
                scale_multistate_brands=0,
                tier2_monthly_price_inr=Decimal("5999.00"),
                brand_queue=[],
            )
        )
        self.assertEqual(clean_55.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(clean_55.economics.labor_cogs_per_brand_inr, Decimal("2502.45"))
        self.assertGreater(clean_55.economics.gross_margin_pct, Decimal("45.00"))

        # 3. Pilot stage (15 brands -> 1 Mid GSTP Rs 44,800) + Bench Rs 1,999 negative/low margin trap
        pilot = evaluate_gstp_pod(
            GSTPPodRequest(
                standard_tier2_brands=15,
                tier2_monthly_price_inr=Decimal("1999.00"),
                brand_queue=[],
            )
        )
        self.assertEqual(pilot.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(pilot.economics.gstp_headcount, 1)
        self.assertIn("LOW_GROSS_MARGIN_BENCH_TRAP", {e.code for e in pilot.exceptions})

        # 4. Forbidden statutory audit / UDIN / proxy DSC / marketplace -> HARD_INTEGRITY_BLOCK
        for bad_task in (
            PodTaskType.STATUTORY_AUDIT_SIGNOFF,
            PodTaskType.UDIN_CERTIFICATE,
            PodTaskType.ROC_FORM_ATTESTATION,
            PodTaskType.GST_DSC_PROXY_SIGNING,
            PodTaskType.MARKETPLACE_STAR_RATING_OR_COMMISSION,
        ):
            blk = evaluate_gstp_pod(
                GSTPPodRequest(
                    standard_tier2_brands=20,
                    assigned_tasks=[PodTaskType.MONTHLY_BOOKKEEPING_BANK_RECON, bad_task],
                )
            )
            self.assertEqual(blk.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
            self.assertEqual(blk.blocked_tasks_count, 1)

    def test_shopify_policy_1_2_1_isolation(self) -> None:
        clean_t1 = check_policy_1_2_1_isolation(
            Policy121CheckRequest(
                surface=BillingSurface.SHOPIFY_EMBEDDED_APP,
                plan_tier=PlanTier.TIER_1_SAAS,
                billing_rail=BillingRail.SHOPIFY_BILLING_API,
                plan_price_inr=Decimal("1499.00"),
            )
        )
        self.assertEqual(clean_t1.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(clean_t1.compliant)
        self.assertEqual(clean_t1.estimated_billing_fee_inr, Decimal("65.96"))

        clean_t2_direct = check_policy_1_2_1_isolation(
            Policy121CheckRequest(
                surface=BillingSurface.DIRECT_WEB_B2B,
                plan_tier=PlanTier.TIER_2_MANAGED,
                billing_rail=BillingRail.RAZORPAY_DIRECT_INR,
                plan_price_inr=Decimal("5999.00"),
                has_external_razorpay_link=True,
            )
        )
        self.assertEqual(clean_t2_direct.safe_end_state, SafeEndState.AUTO_VERIFIED)

        bad_shopify = check_policy_1_2_1_isolation(
            Policy121CheckRequest(
                surface=BillingSurface.SHOPIFY_EMBEDDED_APP,
                plan_tier=PlanTier.TIER_2_MANAGED,
                billing_rail=BillingRail.RAZORPAY_DIRECT_INR,
                has_external_razorpay_link=True,
                gates_app_features_on_tier2=True,
            )
        )
        self.assertEqual(bad_shopify.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertFalse(bad_shopify.compliant)
        self.assertEqual(len(bad_shopify.violations), 4)

    def test_f11_rest_endpoints_csv_upload_and_sqlite_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "lemon_f11_test.db")
            set_workspace_store(store)
            try:
                client = TestClient(app)
                r_home = client.get("/")
                self.assertEqual(r_home.status_code, 200)
                self.assertIn('id="root"', r_home.text)

                r_sample = client.get("/api/v1/banking/sample-bundle")
                self.assertEqual(r_sample.status_code, 200)
                b = r_sample.json()

                resolved_csv = (
                    b["statement_csv"].strip()
                    + "\nBNK-10,2026-12-15,IMPS CR-SHIPROCKET COD REMITTANCE-ORDER #1005,SRUTR2026121501,0.00,1499.00,130520.41\n"
                )
                r_rec = client.post(
                    "/api/v1/banking/reconcile",
                    json={
                        "brand_name": b["brand_name"],
                        "bank_name": b["bank_meta"]["bank_name"],
                        "account_masked": b["bank_meta"]["account_masked"],
                        "rail": "corporate_connected_banking_webhook",
                        "opening_balance": b["bank_meta"]["opening_balance"],
                        "closing_balance": "130520.41",
                        "statement_csv": resolved_csv,
                        "expected_flows": b["expected_flows"],
                        "resolutions": [
                            {"txn_id": "BNK-09", "classification": "owner_drawings", "note": "Drawings"}
                        ],
                        "persist_audit": True,
                    },
                )
                self.assertEqual(r_rec.status_code, 200)
                self.assertEqual(r_rec.json()["books_balanced"], True)

                r_up = client.post(
                    "/api/v1/banking/upload-csv",
                    files={"file": ("hdfc.csv", b["statement_csv"].encode("utf-8"), "text/csv")},
                    data={"opening_balance": "250000.00", "brand_name": "Lemon"},
                )
                self.assertEqual(r_up.status_code, 422)

                r_bad_up = client.post(
                    "/api/v1/banking/upload-csv",
                    files={"file": ("bad.exe", b"mz", "application/octet-stream")},
                )
                self.assertEqual(r_bad_up.status_code, 422)

                r_pod = client.post("/api/v1/pod/evaluate", json=b["pod_default"])
                self.assertEqual(r_pod.status_code, 422)

                r_pol = client.post(
                    "/api/v1/pod/policy-121-check",
                    json={"surface": "shopify_embedded_app", "plan_tier": "tier_1_saas"},
                )
                self.assertEqual(r_pol.status_code, 200)
                ws = store.get_workspace_state()
                self.assertTrue(any(ev.action == "bank_recon_verified" for ev in ws.audit_events))

                # Live fallback without keys surfaces exception & NEEDS_REVIEW summary cleanly
                r_live = client.post(
                    "/api/v1/banking/reconcile",
                    json={
                        "brand_name": b["brand_name"],
                        "bank_name": b["bank_meta"]["bank_name"],
                        "account_masked": b["bank_meta"]["account_masked"],
                        "rail": "corporate_connected_banking_webhook",
                        "opening_balance": b["bank_meta"]["opening_balance"],
                        "closing_balance": "130520.41",
                        "statement_csv": resolved_csv,
                        "expected_flows": b["expected_flows"],
                        "resolutions": [
                            {"txn_id": "BNK-09", "classification": "owner_drawings"}
                        ],
                        "execute_live": True,
                        "persist_audit": True,
                    },
                )
                self.assertEqual(r_live.status_code, 422)
                live_res = r_live.json()["result"]
                self.assertIn(
                    "LIVE_BANKING_CREDENTIALS_MISSING",
                    {e["code"] for e in live_res["exceptions"]},
                )
                self.assertIn("offline sandbox", live_res["plain_english_summary"].lower())
            finally:
                set_workspace_store(None)

    def test_qa_regressions_token_boundary_conflicting_utr_and_resolution_guards(self) -> None:
        from datetime import date
        from src.schema import BankStatementRow

        # 1. "ORDER #10" must NOT match "ORDER #1001" AND non-matching UTRs must NOT fall back to narration
        row_collision = BankStatementRow(
            txn_id="TX-1",
            txn_date=date(2026, 12, 5),
            narration="NEFT CR-ORDER #1001",
            utr="UTR_REAL_999",
            credit=Decimal("500.00"),
        )
        flow_short_ref = ExpectedBankFlow(
            flow_id="FL-10",
            direction="credit",
            utr="",
            reference="ORDER #10",
            expected_amount=Decimal("500.00"),
        )
        res_token = reconcile_bank_statement(
            BankReconRequest(
                opening_balance=Decimal("0.00"),
                rows=[row_collision],
                expected_flows=[flow_short_ref],
            )
        )
        self.assertEqual(res_token.matched_count, 0)
        self.assertEqual(res_token.unmatched_suspense_count, 1)

        row_utr_diff = BankStatementRow(
            txn_id="TX-2",
            txn_date=date(2026, 12, 5),
            narration="NEFT CR-ORDER #1001",
            utr="UTR_BANK_ACTUAL",
            credit=Decimal("500.00"),
        )
        flow_utr_expected = ExpectedBankFlow(
            flow_id="FL-1001",
            direction="credit",
            utr="UTR_EXPECTED_DIFFERENT",
            reference="ORDER #1001",
            expected_amount=Decimal("500.00"),
        )
        res_utr = reconcile_bank_statement(
            BankReconRequest(
                opening_balance=Decimal("0.00"),
                rows=[row_utr_diff],
                expected_flows=[flow_utr_expected],
            )
        )
        self.assertEqual(res_utr.matched_count, 0)
        self.assertEqual(res_utr.unmatched_suspense_count, 1)

        # 2. Unknown resolution txn_id & resolution targeting credit row -> HARD_INTEGRITY_BLOCK
        blk_unknown = reconcile_bank_statement(
            BankReconRequest(
                opening_balance=Decimal("0.00"),
                rows=[row_collision],
                resolutions=[
                    BankSuspenseResolution(txn_id="NO_SUCH_TXN", classification="owner_drawings")
                ],
            )
        )
        self.assertEqual(blk_unknown.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("UNKNOWN_RESOLUTION_TXN_ID", {e.code for e in blk_unknown.exceptions})

        blk_credit = reconcile_bank_statement(
            BankReconRequest(
                opening_balance=Decimal("0.00"),
                rows=[row_collision],
                resolutions=[
                    BankSuspenseResolution(txn_id="TX-1", classification="owner_drawings")
                ],
            )
        )
        self.assertEqual(blk_credit.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("RESOLUTION_ON_CREDIT_ROW_UNSUPPORTED", {e.code for e in blk_credit.exceptions})

        # 3. Resolution trying to override a matched vendor/tax flow -> HARD_INTEGRITY_BLOCK
        row_tax = BankStatementRow(
            txn_id="TX-TAX",
            txn_date=date(2026, 12, 12),
            narration="TAX DR-GST PMT-06 CHALLAN",
            utr="CPIN99",
            debit=Decimal("7070.00"),
        )
        flow_tax = ExpectedBankFlow(
            flow_id="EXP-TAX",
            flow_kind="tax_challan",
            direction="debit",
            utr="CPIN99",
            expected_amount=Decimal("7070.00"),
        )
        blk_conflict = reconcile_bank_statement(
            BankReconRequest(
                opening_balance=Decimal("10000.00"),
                rows=[row_tax],
                expected_flows=[flow_tax],
                resolutions=[
                    BankSuspenseResolution(txn_id="TX-TAX", classification="owner_drawings")
                ],
            )
        )
        self.assertEqual(blk_conflict.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("RESOLUTION_CONFLICTS_WITH_MATCHED_FLOW", {e.code for e in blk_conflict.exceptions})


if __name__ == "__main__":
    unittest.main()
