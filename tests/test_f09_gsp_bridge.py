"""Tests for F09: Official GSP API Bridge (IMS, GSTR-1/1A/2B/3B, Rule 26(1)/88A/88D)."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from src.ai.gsp_client import GSPClient
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.gsp_bridge import (
    compute_gstr3b_utilization,
    evaluate_rule26_auth_routing,
    load_sample_gsp_bundle,
    prepare_gsp_filing_bundle,
    recompute_ims_to_gstr2b,
    validate_gsp_submission,
)
from src.schema import (
    EntityType,
    GSPAuthMode,
    GSPFilingPrepareRequest,
    GSPOutwardSupplyLine,
    GSPReturnType,
    IMSAction,
    IMSDocumentType,
    IMSInvoiceRecord,
    IMSRecomputeRequest,
    SafeEndState,
)


def _sample_req_dict() -> dict:
    b = load_sample_gsp_bundle()
    return {
        "taxpayer_gstin": b["taxpayer_gstin"],
        "brand_name": b["brand_name"],
        "entity_type": b["entity_type"],
        "return_period": b["return_period"],
        "as_of_date": b["as_of_date"],
        "aato_inr": b["aato_inr"],
        "auth_mode": b["auth_mode"],
        "outward_lines": b["outward_lines"],
        "rcm_taxable_value": b["rcm_taxable_value"],
        "rcm_igst": b["rcm_igst"],
        "ims_records": b["ims_records"],
    }


class F09GSPBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "lemon_f09_test.db"
        self.store = WorkspaceStore(self.db_path)
        set_workspace_store(self.store)
        self.client = TestClient(app)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def test_sample_bundle_ims_and_cash_utilization_and_unblock_flow(self) -> None:
        req = GSPFilingPrepareRequest.model_validate(_sample_req_dict())
        res = prepare_gsp_filing_bundle(req)

        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(res.auth_routing.routing_valid)
        self.assertTrue(res.auth_routing.dsc_mandatory)
        # Initial bundle has IMS-05 as no_action (books_matched=False) -> deemed-accept risk!
        self.assertEqual(res.ims_summary.no_action_risk_count, 1)
        self.assertEqual(res.ims_summary.table_4d1_ineligible_itc, Decimal("210.00"))
        self.assertEqual(res.ims_summary.held_pending_itc, Decimal("3600.00"))
        # GSTR-3B submission MUST block until IMS-05 unrecognized bill is resolved
        g3b_blocks = validate_gsp_submission(res, GSPReturnType.GSTR3B, True)
        self.assertTrue(any(e.code == "UNRESOLVED_IMS_DEEMED_ACCEPT_RISK" for e in g3b_blocks))

        # Reject IMS-05 -> 2B ITC becomes 4000 + 3330 - 500 = 6830.00 (+ 596.70 RCM = 7426.70)
        fixed = _sample_req_dict()
        fixed["ims_records"] = [
            {**r, "action": "reject"} if r["ims_id"] == "IMS-05" else r
            for r in fixed["ims_records"]
        ]
        res2 = prepare_gsp_filing_bundle(GSPFilingPrepareRequest.model_validate(fixed))
        self.assertEqual(res2.ims_summary.no_action_risk_count, 0)
        self.assertEqual(res2.ims_summary.recomputed_2b_net_itc, Decimal("6830.00"))
        self.assertEqual(res2.gstr3b_utilization.output_igst, Decimal("11900.00"))
        self.assertEqual(res2.gstr3b_utilization.output_cgst, Decimal("1000.00"))
        self.assertEqual(res2.gstr3b_utilization.output_sgst, Decimal("1000.00"))
        self.assertEqual(res2.gstr3b_utilization.cash_payable_rcm_igst, Decimal("596.70"))
        self.assertEqual(res2.gstr3b_utilization.total_cash_payable, Decimal("7070.00"))
        self.assertEqual(validate_gsp_submission(res2, GSPReturnType.GSTR3B, True), [])

    def test_rule26_dsc_vs_evc_and_rule67a_nil_return(self) -> None:
        # Pvt Ltd non-Nil EVC MUST fail closed
        for entity in (EntityType.PRIVATE_LIMITED, EntityType.LLP, EntityType.OPC):
            r, exs = evaluate_rule26_auth_routing(
                entity, GSPAuthMode.EVC_OTP, is_nil_return=False
            )
            self.assertFalse(r.routing_valid)
            self.assertTrue(any(e.code == "RULE_26_1_DSC_REQUIRED" for e in exs))

            # Rule 67A Nil return allows EVC OTP!
            r_nil, exs_nil = evaluate_rule26_auth_routing(
                entity, GSPAuthMode.EVC_OTP, is_nil_return=True
            )
            self.assertTrue(r_nil.routing_valid)
            self.assertTrue(r_nil.nil_return_evc_exception)
            self.assertEqual(exs_nil, [])

        # Proprietorship & Partnership allow EVC OTP on normal returns
        for entity in (EntityType.PROPRIETORSHIP, EntityType.PARTNERSHIP):
            r_ok, exs_ok = evaluate_rule26_auth_routing(
                entity, GSPAuthMode.EVC_OTP, is_nil_return=False
            )
            self.assertTrue(r_ok.routing_valid)
            self.assertEqual(exs_ok, [])

    def test_ims_forbidden_pending_cn_rcm_and_excess_cn_4b2(self) -> None:
        # Pending on original_credit_note or rcm_invoice MUST be hard blocked
        req = IMSRecomputeRequest(
            recipient_gstin="27AABCL1234C1Z4",
            return_period="122026",
            records=[
                IMSInvoiceRecord(
                    ims_id="IMS-CN-PEND",
                    supplier_gstin="24AABCS4321D1ZZ",
                    supplier_name="Surat Looms",
                    invoice_no="CN-1",
                    invoice_date=date(2026, 12, 5),
                    doc_type=IMSDocumentType.ORIGINAL_CREDIT_NOTE,
                    taxable_value=Decimal("5000.00"),
                    igst=Decimal("250.00"),
                    action=IMSAction.PENDING,
                ),
                IMSInvoiceRecord(
                    ims_id="IMS-RCM-PEND",
                    supplier_gstin="06AABCB7890E1ZO",
                    supplier_name="Transport GTA",
                    invoice_no="RCM-1",
                    invoice_date=date(2026, 12, 6),
                    doc_type=IMSDocumentType.RCM_INVOICE,
                    taxable_value=Decimal("2000.00"),
                    igst=Decimal("100.00"),
                    action=IMSAction.PENDING,
                ),
            ],
        )
        res = recompute_ims_to_gstr2b(req)
        self.assertEqual(res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertEqual(
            sum(1 for e in res.exceptions if e.code == "IMS_PENDING_FORBIDDEN_ON_CN_OR_RCM"),
            2,
        )

        # Accepted Credit Note larger than invoice must clamp 4(A)(5) >= 0 and push excess to 4(B)(2)
        cn_excess = recompute_ims_to_gstr2b(
            IMSRecomputeRequest(
                recipient_gstin="27AABCL1234C1Z4",
                return_period="122026",
                records=[
                    IMSInvoiceRecord(
                        ims_id="IMS-CN-BIG",
                        supplier_gstin="24AABCS4321D1ZZ",
                        supplier_name="Surat Looms",
                        invoice_no="CN-BIG",
                        invoice_date=date(2026, 12, 5),
                        doc_type=IMSDocumentType.ORIGINAL_CREDIT_NOTE,
                        taxable_value=Decimal("5000.00"),
                        igst=Decimal("900.00"),
                        action=IMSAction.ACCEPT,
                    )
                ],
            )
        )
        self.assertEqual(cn_excess.recomputed_2b_net_itc, Decimal("0.00"))
        self.assertEqual(cn_excess.table_4b2_itc_reversal, Decimal("900.00"))

    def test_rule88a_igst_surplus_exhaustion_and_no_cgst_sgst_cross_use(self) -> None:
        # Output: IGST 1000, CGST 2000, SGST 2000; RCM 500 cash
        # ITC: IGST 4000, CGST 2000, SGST 500
        # Rule 88A mandates: IGST 4000 covers IGST 1000 + CGST 2000 + SGST 1000 FIRST!
        # Remaining SGST output = 1000 -> covered by SGST ITC 500 -> cash SGST = 500!
        # Unused CGST ITC = 2000 carries forward (CANNOT pay SGST 500!). RCM 500 stays Cash!
        util = compute_gstr3b_utilization(
            output_igst=Decimal("1000.00"),
            output_cgst=Decimal("2000.00"),
            output_sgst=Decimal("2000.00"),
            rcm_igst=Decimal("500.00"),
            itc_igst=Decimal("4000.00"),
            itc_cgst=Decimal("2000.00"),
            itc_sgst=Decimal("500.00"),
            table_4a3_rcm_itc=Decimal("500.00"),
            table_4a5_eligible_itc=Decimal("6000.00"),
            table_4b2_reversal=Decimal("0.00"),
            table_4d1_ineligible=Decimal("0.00"),
        )
        self.assertEqual(util.cash_payable_igst, Decimal("0.00"))
        self.assertEqual(util.cash_payable_cgst, Decimal("0.00"))
        self.assertEqual(util.cash_payable_sgst, Decimal("500.00"))
        self.assertEqual(util.cash_payable_rcm_igst, Decimal("500.00"))
        self.assertEqual(util.total_cash_payable, Decimal("1000.00"))
        self.assertEqual(util.closing_itc_cgst, Decimal("2000.00"))
        self.assertEqual(util.closing_itc_sgst, Decimal("0.00"))

    def test_gstr1a_single_use_rule88d_and_3year_time_bar_blocks(self) -> None:
        base = _sample_req_dict()
        base["ims_records"] = [
            {**r, "action": "reject"} if r["ims_id"] == "IMS-05" else r
            for r in base["ims_records"]
        ]
        late_inv = [
            GSPOutwardSupplyLine(
                doc_no="INV-LATE-01",
                supply_kind="b2b",
                recipient_gstin="29AABCK7788M1ZL",
                place_of_supply="29",
                hsn_code="610910",
                taxable_value=Decimal("10000.00"),
                igst=Decimal("500.00"),
            ).model_dump(mode="json")
        ]

        # Valid GSTR-1A when GSTR-1 filed & GSTR-3B not filed
        g1a_ok = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest.model_validate(
                {**base, "gstr1_already_filed": True, "late_adjustments": late_inv}
            )
        )
        self.assertTrue(g1a_ok.gstr1a_required)
        self.assertEqual(g1a_ok.gstr3b_utilization.output_igst, Decimal("12400.00"))

        # Single-use GSTR-1A already filed MUST hard block
        g1a_twice = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest.model_validate(
                {
                    **base,
                    "gstr1_already_filed": True,
                    "gstr1a_already_filed": True,
                    "late_adjustments": late_inv,
                }
            )
        )
        self.assertEqual(g1a_twice.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(
            any(e.code == "GSTR1A_ALREADY_FILED_ONCE" for e in g1a_twice.exceptions)
        )

        # Rule 88D excess ITC over 2B MUST hard block
        r88d = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest.model_validate(
                {**base, "claimed_itc_override": "50000.00"}
            )
        )
        self.assertFalse(r88d.rule_88d_compliant)
        self.assertEqual(r88d.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(any(e.code == "RULE_88D_EXCESS_ITC_OVER_2B" for e in r88d.exceptions))

        # 3-year time-bar expired period (e.g. 042020 as of Dec 2026) MUST hard block
        old_period = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest.model_validate({**base, "return_period": "042020"})
        )
        self.assertEqual(old_period.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(
            any(e.code == "GST_3YEAR_TIME_BAR_EXPIRED" for e in old_period.exceptions)
        )

    def test_gsp_transport_ssrf_malformed_200_and_live_mock(self) -> None:
        # SSRF / gst.gov.in consumer portal URL MUST be rejected
        for bad_url in (
            "https://gst.gov.in",
            "http://api.sandbox.co.in",
            "https://169.254.169.254",
            "https://api.sandbox.co.in:8443",
        ):
            bad_cli = GSPClient(base_url=bad_url, offline_mode=True)
            mode, _, _, exs = bad_cli.submit_return(
                return_type=GSPReturnType.GSTR3B,
                taxpayer_gstin="27AABCL1234C1Z4",
                return_period="122026",
                auth_mode=GSPAuthMode.DSC_CLASS3,
                payload={"ok": True},
                execute_live=False,
            )
            self.assertEqual(mode, "blocked")
            self.assertTrue(any(e.code == "GSP_HOST_BLOCKED" for e in exs))

        # Malformed HTTP 200 HTML MUST fail closed
        gsp_bad = GSPClient(
            api_key="gsp_secret_xyz",
            offline_mode=False,
            transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<html>502</html>")),
        )
        mode_bad, _, _, exs_bad = gsp_bad.submit_return(
            return_type=GSPReturnType.GSTR3B,
            taxpayer_gstin="27AABCL1234C1Z4",
            return_period="122026",
            auth_mode=GSPAuthMode.DSC_CLASS3,
            payload={"ok": True},
            execute_live=True,
        )
        self.assertEqual(mode_bad, "blocked")
        self.assertTrue(any(e.code == "GSP_MALFORMED_RESPONSE" for e in exs_bad))

        # Clean live GSP MockTransport
        secret = "gsp_live_key_do_not_leak"
        gsp_ok = GSPClient(
            api_key=secret,
            offline_mode=False,
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, json={"data": {"arn": "AA2712260012345"}})
            ),
        )
        mode_ok, host_ok, ref_ok, exs_ok = gsp_ok.submit_return(
            return_type=GSPReturnType.GSTR3B,
            taxpayer_gstin="27AABCL1234C1Z4",
            return_period="122026",
            auth_mode=GSPAuthMode.DSC_CLASS3,
            payload={"ok": True},
            execute_live=True,
        )
        self.assertEqual(mode_ok, "live_gsp_api")
        self.assertEqual(host_ok, "test-api.sandbox.co.in")
        self.assertEqual(ref_ok, "AA2712260012345")
        self.assertEqual(exs_ok, [])
        self.assertNotIn(secret, ref_ok)

    def test_api_roundtrip_stage_and_sqlite_audit_log(self) -> None:
        r_sample = self.client.get("/api/v1/gsp/sample-bundle")
        self.assertEqual(r_sample.status_code, 200)
        fixed = _sample_req_dict()
        fixed["ims_records"] = [
            {**r, "action": "reject"} if r["ims_id"] == "IMS-05" else r
            for r in fixed["ims_records"]
        ]

        # Stage without explicit_founder_approval -> 422
        r_no = self.client.post(
            "/api/v1/gsp/stage-or-file",
            json={**fixed, "return_type": "gstr3b", "explicit_founder_approval": False},
        )
        self.assertEqual(r_no.status_code, 422)

        # Stage with explicit_founder_approval -> 200 + SQLite audit log
        r_yes = self.client.post(
            "/api/v1/gsp/stage-or-file",
            json={
                **fixed,
                "return_type": "gstr3b",
                "explicit_founder_approval": True,
                "execute_live": False,
                "persist_audit": True,
            },
        )
        self.assertEqual(r_yes.status_code, 200)
        body = r_yes.json()
        self.assertEqual(body["mode"], "offline_gsp_sandbox")
        self.assertTrue(body["arn_or_reference_id"].startswith("ARN-SIM-GSTR3B-122026"))
        ws = self.store.get_workspace_state()
        self.assertTrue(any(e.action == "gsp_return_staged" for e in ws.audit_events))

        # Staging ims_save when IMS-05 deemed-accept risk exists -> HTTP 422 NEEDS_REVIEW
        raw_bundle = _sample_req_dict()
        r_ims_warn = self.client.post(
            "/api/v1/gsp/stage-or-file",
            json={**raw_bundle, "return_type": "ims_save", "explicit_founder_approval": True},
        )
        self.assertEqual(r_ims_warn.status_code, 422)
        self.assertEqual(r_ims_warn.json()["safe_end_state"], "needs_review")

    def test_statutory_edge_fixes_rcm_4b2_split_b2c_cn_duplicate_and_sec17_risk(self) -> None:
        # 1. IMS rcm_invoice accept -> Cash RCM + 4(A)(3), NEVER Table 4(A)(5)!
        rcm_prep = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin="27AABCL1234C1Z4",
                entity_type=EntityType.PRIVATE_LIMITED,
                return_period="122026",
                auth_mode=GSPAuthMode.DSC_CLASS3,
                ims_records=[
                    IMSInvoiceRecord(
                        ims_id="IMS-RCM-ACC",
                        supplier_gstin="06AABCB7890E1ZO",
                        supplier_name="Transport GTA",
                        invoice_no="RCM-99",
                        invoice_date=date(2026, 12, 8),
                        doc_type=IMSDocumentType.RCM_INVOICE,
                        taxable_value=Decimal("1000.00"),
                        igst=Decimal("180.00"),
                        action=IMSAction.ACCEPT,
                    )
                ],
            )
        )
        self.assertEqual(rcm_prep.ims_summary.recomputed_2b_net_itc, Decimal("0.00"))
        self.assertEqual(rcm_prep.gstr3b_utilization.table_4a5_eligible_itc, Decimal("0.00"))
        self.assertEqual(rcm_prep.gstr3b_utilization.table_4a3_rcm_itc, Decimal("180.00"))
        self.assertEqual(rcm_prep.gstr3b_utilization.cash_payable_rcm_igst, Decimal("180.00"))
        self.assertEqual(rcm_prep.gstr3b_utilization.total_cash_payable, Decimal("180.00"))

        # 2. Rule 67A Nil check MUST block Pvt Ltd EVC OTP if accepted CN causes 4(B)(2) reversal cash!
        cn_only_prep = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin="27AABCL1234C1Z4",
                entity_type=EntityType.PRIVATE_LIMITED,
                return_period="122026",
                auth_mode=GSPAuthMode.EVC_OTP,
                ims_records=[
                    IMSInvoiceRecord(
                        ims_id="IMS-CN-NIL-TRAP",
                        supplier_gstin="24AABCS4321D1ZZ",
                        supplier_name="Surat Looms",
                        invoice_no="CN-TRAP",
                        invoice_date=date(2026, 12, 5),
                        doc_type=IMSDocumentType.ORIGINAL_CREDIT_NOTE,
                        taxable_value=Decimal("1000.00"),
                        igst=Decimal("180.00"),
                        action=IMSAction.ACCEPT,
                    )
                ],
            )
        )
        self.assertFalse(cn_only_prep.is_nil_return)
        self.assertEqual(cn_only_prep.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(
            any(ex.code == "RULE_26_1_DSC_REQUIRED" for ex in cn_only_prep.exceptions)
        )

        # 3. SGST 4(B)(2) reversal MUST NEVER consume CGST ITC (zero Sec 49(5) cross-deduction!)
        cross_rev = compute_gstr3b_utilization(
            output_igst=Decimal("0.00"),
            output_cgst=Decimal("1000.00"),
            output_sgst=Decimal("1000.00"),
            rcm_igst=Decimal("0.00"),
            itc_igst=Decimal("0.00"),
            itc_cgst=Decimal("900.00"),
            itc_sgst=Decimal("0.00"),
            table_4a3_rcm_itc=Decimal("0.00"),
            table_4a5_eligible_itc=Decimal("900.00"),
            table_4b2_reversal=Decimal("450.00"),
            table_4b2_sgst_reversal=Decimal("450.00"),
        )
        self.assertEqual(cross_rev.cash_payable_cgst, Decimal("100.00"))
        self.assertEqual(cross_rev.cash_payable_sgst, Decimal("1450.00"))

        # 4. B2C credit note (blank recipient_gstin) nets in b2cs cleanly (NO "B2C_RTO" in cdnr)
        b2c_cn = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin="27AABCL1234C1Z4",
                entity_type=EntityType.PROPRIETORSHIP,
                return_period="122026",
                auth_mode=GSPAuthMode.EVC_OTP,
                outward_lines=[
                    GSPOutwardSupplyLine(
                        doc_no="B2C-MH-1",
                        supply_kind="b2c",
                        place_of_supply="27",
                        hsn_code="610910",
                        taxable_value=Decimal("10000.00"),
                        cgst=Decimal("250.00"),
                        sgst=Decimal("250.00"),
                    ),
                    GSPOutwardSupplyLine(
                        doc_no="B2C-CN-1",
                        supply_kind="cdnr_credit_note",
                        recipient_gstin="",
                        place_of_supply="27",
                        hsn_code="610910",
                        taxable_value=Decimal("2000.00"),
                        cgst=Decimal("50.00"),
                        sgst=Decimal("50.00"),
                    ),
                ],
            )
        )
        self.assertEqual(b2c_cn.gstr1_payload["cdnr"], [])
        self.assertEqual(b2c_cn.gstr1_payload["b2cs"][0]["txval"], "8000.00")

        # 5. Unmatched Sec 17(5) NO_ACTION still triggers IMS_DEEMED_ACCEPT_RISK, and duplicate doc_no + bad splits block!
        dup_bad = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin="27AABCL1234C1Z4",
                entity_type=EntityType.PRIVATE_LIMITED,
                return_period="122026",
                auth_mode=GSPAuthMode.DSC_CLASS3,
                rcm_taxable_value=Decimal("1000.00"),
                rcm_igst=Decimal("0.00"),
                outward_lines=[
                    GSPOutwardSupplyLine(
                        doc_no="INV-DUP",
                        supply_kind="b2b",
                        recipient_gstin="29AABCK7788M1ZL",
                        place_of_supply="29",
                        hsn_code="610910",
                        taxable_value=Decimal("1000.00"),
                        cgst=Decimal("50.00"),
                        igst=Decimal("50.00"),
                    ),
                    GSPOutwardSupplyLine(
                        doc_no="INV-DUP",
                        supply_kind="b2b",
                        recipient_gstin="29AABCK7788M1ZL",
                        place_of_supply="29",
                        hsn_code="610910",
                        taxable_value=Decimal("1000.00"),
                        igst=Decimal("50.00"),
                    ),
                ],
                ims_records=[
                    IMSInvoiceRecord(
                        ims_id="IMS-UNMATCHED-17-5",
                        supplier_gstin="27AABCG5544H1ZM",
                        supplier_name="Random Cafe",
                        invoice_no="CAFE-9",
                        invoice_date=date(2026, 12, 9),
                        taxable_value=Decimal("1000.00"),
                        cgst=Decimal("25.00"),
                        sgst=Decimal("25.00"),
                        books_matched=False,
                        sec_17_5_ineligible=True,
                        action=IMSAction.NO_ACTION,
                    )
                ],
            )
        )
        codes = {e.code for e in dup_bad.exceptions}
        self.assertIn("INVALID_RCM_FIGURES", codes)
        self.assertIn("MIXED_CGST_IGST_TAX_HEADS", codes)
        self.assertIn("DUPLICATE_OUTWARD_DOC_NO", codes)
        self.assertIn("IMS_DEEMED_ACCEPT_RISK", codes)
        self.assertEqual(dup_bad.ims_summary.no_action_risk_count, 1)

        # 6. Duplicate GSTR-1 / GSTR-3B re-filing blocked by validate_gsp_submission
        filed_g1 = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin="27AABCL1234C1Z4",
                entity_type=EntityType.PRIVATE_LIMITED,
                return_period="122026",
                auth_mode=GSPAuthMode.DSC_CLASS3,
                gstr1_already_filed=True,
            )
        )
        self.assertTrue(
            any(
                b.code == "GSTR1_ALREADY_FILED"
                for b in validate_gsp_submission(filed_g1, GSPReturnType.GSTR1, True)
            )
        )


if __name__ == "__main__":
    unittest.main()
