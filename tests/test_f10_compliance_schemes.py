"""Unit and REST API contract tests for Feature F10 (Compliance Calendar, Alerts & Honest Govt Schemes)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import _build_initial_sample_drafts, app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.compliance_schemes import (
    build_compliance_calendar,
    build_compliance_overview,
    evaluate_govt_schemes,
    evaluate_regulatory_alerts,
    load_sample_compliance_profile,
)
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.ingest.gstr2b_json import load_sample_gstr2b_json
from src.ingest.razorpay_csv import parse_razorpay_settlement_csv
from src.ingest.shiprocket_csv import parse_shiprocket_csv
from src.ingest.shopify_csv import parse_shopify_orders
from src.schema import (
    BrandProfile,
    BusinessActivityModel,
    ComplianceProfileRequest,
    EntityType,
    MSMETier,
    SafeEndState,
    SchemeEligibilityStatus,
    WorkspaceBillApproveRequest,
)

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = ROOT / "datasets" / "sample_d2c_month"


class TestF10ComplianceAndSchemes(unittest.TestCase):
    def _sample_profile(self, key: str) -> ComplianceProfileRequest:
        presets = load_sample_compliance_profile()["presets"]
        return ComplianceProfileRequest.model_validate(presets[key])

    def test_qrmp_group1_22nd_vs_group2_24th_and_over_5cr_hard_block(self) -> None:
        dl_req = self._sample_profile("qrmp_delhi_brand")
        dl_cal = build_compliance_calendar(dl_req)
        self.assertEqual(dl_cal.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("Group 2 (24th due date)", dl_cal.qrmp_state_group)
        q_3b_dl = [d for d in dl_cal.deadlines if d.form_code == "GSTR-3B (QRMP)"][0]
        self.assertEqual(q_3b_dl.due_date, date(2027, 1, 24))

        mh_req = dl_req.model_copy(
            update={"brand_state": "MH", "brand_gstin": "27AABCL1234C1Z4"}
        )
        mh_cal = build_compliance_calendar(mh_req)
        q_3b_mh = [d for d in mh_cal.deadlines if d.form_code == "GSTR-3B (QRMP)"][0]
        self.assertEqual(q_3b_mh.due_date, date(2027, 1, 22))
        self.assertIn("Group 1 (22nd due date)", mh_cal.qrmp_state_group)

        bad_qrmp = dl_req.model_copy(
            update={"prior_fy_turnover_inr": Decimal("55000000.00")}
        )
        blocked_cal = build_compliance_calendar(bad_qrmp)
        self.assertEqual(blocked_cal.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("QRMP_INELIGIBLE_OVER_5CR", {e.code for e in blocked_cal.exceptions})

    def test_march_tds_due_apr_30_and_sole_prop_under_1cr_tds_exempt(self) -> None:
        mar_req = self._sample_profile("d2c_growth_pvt_ltd").model_copy(
            update={"as_of_date": date(2027, 3, 25), "horizon_days": 45}
        )
        cal = build_compliance_calendar(mar_req)
        tds_march = [
            d
            for d in cal.deadlines
            if d.form_code == "ITNS 281 (TDS)" and "Mar 2027" in d.title
        ]
        self.assertEqual(len(tds_march), 1)
        self.assertEqual(tds_march[0].due_date, date(2027, 4, 30))

        sp_req = self._sample_profile("sole_prop_under_1cr")
        sp_cal = build_compliance_calendar(sp_req)
        self.assertEqual(sp_cal.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(any(d.category.value == "tds" for d in sp_cal.deadlines))
        self.assertFalse(any(d.category.value == "roc_mca" for d in sp_cal.deadlines))

    def test_entity_specific_roc_opc_sep27_pvt_oct30_llp_forms(self) -> None:
        pvt_req = self._sample_profile("d2c_growth_pvt_ltd").model_copy(
            update={"as_of_date": date(2026, 9, 15), "horizon_days": 90}
        )
        pvt_cal = build_compliance_calendar(pvt_req)
        pvt_aoc4 = [d for d in pvt_cal.deadlines if d.form_code == "Form AOC-4"][0]
        self.assertEqual(pvt_aoc4.due_date, date(2026, 10, 30))

        opc_cal = build_compliance_calendar(
            pvt_req.model_copy(update={"entity_type": EntityType.OPC})
        )
        opc_aoc4 = [d for d in opc_cal.deadlines if d.form_code == "Form AOC-4"][0]
        self.assertEqual(opc_aoc4.due_date, date(2026, 9, 27))

        llp_cal = build_compliance_calendar(
            pvt_req.model_copy(
                update={
                    "entity_type": EntityType.LLP,
                    "as_of_date": date(2026, 5, 1),
                    "horizon_days": 190,
                }
            )
        )
        llp_forms = {d.form_code: d.due_date for d in llp_cal.deadlines if d.category.value == "roc_mca"}
        self.assertEqual(llp_forms["LLP Form 11"], date(2026, 5, 30))
        self.assertEqual(llp_forms["LLP Form 8"], date(2026, 10, 30))

    def test_honest_govt_schemes_exclusions_and_math(self) -> None:
        growth_req = self._sample_profile("d2c_growth_pvt_ltd")
        growth_res = evaluate_govt_schemes(growth_req)
        self.assertEqual(growth_res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(growth_res.msme_tier, MSMETier.MICRO)
        self.assertEqual(growth_res.total_direct_savings_inr, Decimal("9000.00"))
        self.assertEqual(growth_res.total_cashflow_unlocked_inr, Decimal("120000.00"))
        self.assertEqual(growth_res.total_conditional_reimbursement_inr, Decimal("20000.00"))

        sp_req = self._sample_profile("sole_prop_under_1cr")
        sp_res = evaluate_govt_schemes(sp_req)
        self.assertEqual(sp_res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(sp_res.total_direct_savings_inr, Decimal("0.00"))
        self.assertEqual(sp_res.total_conditional_reimbursement_inr, Decimal("0.00"))
        by_id = {s.scheme_id: s for s in sp_res.schemes}
        self.assertEqual(by_id["SCHEME_UDYAM_TM_FEE_REBATE"].status, SchemeEligibilityStatus.NOT_ELIGIBLE)
        self.assertEqual(by_id["SCHEME_MSME_IPR_REIMBURSEMENT"].status, SchemeEligibilityStatus.NOT_ELIGIBLE)
        self.assertEqual(by_id["SCHEME_SEC_43BH_PAYMENT_SHIELD"].status, SchemeEligibilityStatus.NOT_ELIGIBLE)
        self.assertEqual(by_id["SCHEME_DPIIT_STARTUP_INDIA"].status, SchemeEligibilityStatus.NOT_ELIGIBLE)

        medium_req = growth_req.model_copy(
            update={
                "prior_fy_turnover_inr": Decimal("1200000000.00"),
                "aato_inr": Decimal("1500000000.00"),
                "activity_model": BusinessActivityModel.IN_HOUSE_MANUFACTURING,
            }
        )
        med_res = evaluate_govt_schemes(medium_req)
        self.assertEqual(med_res.msme_tier, MSMETier.MEDIUM)
        med_map = {s.scheme_id: s for s in med_res.schemes}
        self.assertEqual(med_map["SCHEME_MSME_IPR_REIMBURSEMENT"].status, SchemeEligibilityStatus.NOT_ELIGIBLE)
        self.assertEqual(med_map["SCHEME_SEC_43BH_PAYMENT_SHIELD"].status, SchemeEligibilityStatus.NOT_ELIGIBLE)
        self.assertEqual(med_map["SCHEME_CGTMSE_CREDIT_GUARANTEE"].status, SchemeEligibilityStatus.NOT_ELIGIBLE)

        bad_export = evaluate_govt_schemes(
            growth_req.model_copy(
                update={"aato_inr": Decimal("100000.00"), "export_turnover_inr": Decimal("500000.00")}
            )
        )
        self.assertEqual(bad_export.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("EXPORT_TURNOVER_EXCEEDS_AATO", {e.code for e in bad_export.exceptions})

    def test_workspace_hydration_and_all_rest_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "lemon_f10_test.db")
            set_workspace_store(store)
            try:
                recon_dt = date(2026, 12, 14)
                orders = parse_shopify_orders((SAMPLE_DIR / "shopify_orders.csv").read_text(encoding="utf-8"), default_date=recon_dt)
                shipments = parse_shiprocket_csv((SAMPLE_DIR / "shiprocket_shipments.csv").read_text(encoding="utf-8"), default_date=recon_dt)
                settlements = parse_razorpay_settlement_csv((SAMPLE_DIR / "razorpay_settlements.csv").read_text(encoding="utf-8"), default_date=recon_dt)
                sales = reconcile_d2c_sales(
                    orders=orders,
                    shipments=shipments,
                    settlements=settlements,
                    seller_state="MH",
                    recon_date=recon_dt,
                )
                store.seed_workspace(
                    brand_profile=BrandProfile(),
                    bills=_build_initial_sample_drafts("27AABCL1234C1Z4"),
                    sales_summary=sales,
                    sales_recon_date=recon_dt,
                    gstr2b_json=load_sample_gstr2b_json(),
                    booking_date=recon_dt,
                )
                store.approve_or_update_bill(
                    "BILL-04",
                    WorkspaceBillApproveRequest(founder_approved=True),
                )

                client = TestClient(app)
                r_sample = client.get("/api/v1/compliance/sample-profile")
                self.assertEqual(r_sample.status_code, 200)
                default_prof = r_sample.json()["default_profile"]

                r_ov = client.post(
                    "/api/v1/compliance/overview",
                    json={**default_prof, "use_workspace_books": True},
                )
                self.assertEqual(r_ov.status_code, 422)
                ov_body = r_ov.json()["result"]
                self.assertTrue(ov_body["workspace_signals"]["hydrated_from_workspace"])
                self.assertEqual(ov_body["workspace_signals"]["verified_rcm_igst_payable"], "596.70")
                alert_ids = {a["rule_id"] for a in ov_body["regulatory_feed"]["alerts"]}
                self.assertIn("REG_SEC_17_5_BLOCKED_ITC", alert_ids)
                self.assertIn("REG_FOREIGN_SAAS_RCM_CASH", alert_ids)

                sp_prof = r_sample.json()["presets"]["sole_prop_under_1cr"]
                r_cal_sp = client.post("/api/v1/compliance/calendar", json=sp_prof)
                self.assertEqual(r_cal_sp.status_code, 200)
                r_sch_sp = client.post("/api/v1/compliance/schemes", json=sp_prof)
                self.assertEqual(r_sch_sp.status_code, 200)
                r_alerts = client.post(
                    "/api/v1/compliance/alerts",
                    json={**default_prof, "use_workspace_books": True},
                )
                self.assertEqual(r_alerts.status_code, 422)

                r_bad = client.post(
                    "/api/v1/compliance/overview",
                    json={**default_prof, "qrmp_opted": True, "prior_fy_turnover_inr": "60000000.00"},
                )
                self.assertEqual(r_bad.status_code, 422)
                self.assertEqual(r_bad.json()["safe_end_state"], "hard_integrity_block")

                r_home = client.get("/")
                self.assertEqual(r_home.status_code, 200)
                self.assertIn('id="root"', r_home.text)
            finally:
                set_workspace_store(None)

    def test_alerts_sole_prop_194c_exempt_and_over_5cr_einvoice(self) -> None:
        sp_alerts = evaluate_regulatory_alerts(self._sample_profile("sole_prop_under_1cr"))
        tds_alerts = [a for a in sp_alerts.alerts if a.rule_id == "REG_META_INDIA_194C_TDS"]
        self.assertEqual(len(tds_alerts), 1)
        self.assertEqual(tds_alerts[0].severity.value, "low")
        self.assertIn("does NOT apply", tds_alerts[0].triggered_by)

        einv_alerts = evaluate_regulatory_alerts(self._sample_profile("over_5cr_einvoice_brand"))
        einv = [a for a in einv_alerts.alerts if a.rule_id == "REG_EINVOICE_5CR_MANDATE"]
        self.assertEqual(len(einv), 1)
        self.assertEqual(einv[0].severity.value, "critical")

        ov = build_compliance_overview(self._sample_profile("sole_prop_under_1cr"))
        self.assertEqual(ov.calendar.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(ov.govt_schemes.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(ov.safe_end_state, SafeEndState.NEEDS_REVIEW)
        d = json.loads(ov.model_dump_json())
        self.assertEqual(d["govt_schemes"]["total_direct_savings_inr"], "0.00")

        clean_micro = ComplianceProfileRequest(
            brand_name="Solo Craft Micro",
            entity_type=EntityType.PROPRIETORSHIP,
            brand_state="MH",
            brand_gstin="",
            product_category="brand_design_services",
            activity_model=BusinessActivityModel.SERVICES_ONLY,
            prior_fy_turnover_inr=Decimal("800000.00"),
            aato_inr=Decimal("1000000.00"),
            gst_registered=False,
            ships_interstate=False,
            sells_on_marketplace=False,
            exports_goods=False,
            export_turnover_inr=Decimal("0.00"),
            uses_foreign_saas_usd=False,
            runs_meta_india_ads=False,
            buys_from_micro_small_vendors=False,
            has_udyam=True,
            plans_trademark_filing=False,
            as_of_date=date(2026, 12, 20),
            horizon_days=30,
        )
        clean_ov = build_compliance_overview(clean_micro)
        self.assertEqual(clean_ov.safe_end_state, SafeEndState.AUTO_VERIFIED)

    def test_qa_regressions_empty_pending_rcm_export_zero_aato_opc_dpiit_and_services_20l(self) -> None:
        growth = self._sample_profile("d2c_growth_pvt_ltd")

        # 1. Empty workspace with use_workspace_books=True must NOT emit book_amount_inr="0.00"
        with tempfile.TemporaryDirectory() as tmp:
            empty_store = WorkspaceStore(Path(tmp) / "empty_f10.db")
            set_workspace_store(empty_store)
            try:
                client = TestClient(app)
                r_empty = client.post(
                    "/api/v1/compliance/alerts",
                    json={**json.loads(growth.model_dump_json()), "use_workspace_books": True},
                )
                rcm_empty = [
                    a
                    for a in r_empty.json()["result"]["alerts"]
                    if a["rule_id"] == "REG_FOREIGN_SAAS_RCM_CASH"
                ][0]
                self.assertIsNone(rcm_empty["book_amount_inr"])

                # Seed WITHOUT approving BILL-04 -> pending Rs 596.70 RCM must surface cleanly
                empty_store.seed_workspace(
                    brand_profile=BrandProfile(),
                    bills=_build_initial_sample_drafts("27AABCL1234C1Z4"),
                    sales_summary=reconcile_d2c_sales(
                        orders=parse_shopify_orders((SAMPLE_DIR / "shopify_orders.csv").read_text(encoding="utf-8"), default_date=date(2026, 12, 14)),
                        shipments=parse_shiprocket_csv((SAMPLE_DIR / "shiprocket_shipments.csv").read_text(encoding="utf-8"), default_date=date(2026, 12, 14)),
                        settlements=parse_razorpay_settlement_csv((SAMPLE_DIR / "razorpay_settlements.csv").read_text(encoding="utf-8"), default_date=date(2026, 12, 14)),
                        seller_state="MH",
                        recon_date=date(2026, 12, 14),
                    ),
                    sales_recon_date=date(2026, 12, 14),
                    gstr2b_json=load_sample_gstr2b_json(),
                    booking_date=date(2026, 12, 14),
                )
                r_pending = client.post(
                    "/api/v1/compliance/overview",
                    json={**json.loads(growth.model_dump_json()), "use_workspace_books": True},
                )
                ov_p = r_pending.json()["result"]
                self.assertEqual(ov_p["workspace_signals"]["pending_rcm_igst_payable"], "596.70")
                rcm_pend = [
                    a
                    for a in ov_p["regulatory_feed"]["alerts"]
                    if a["rule_id"] == "REG_FOREIGN_SAAS_RCM_CASH"
                ][0]
                self.assertEqual(rcm_pend["book_amount_inr"], "596.70")
            finally:
                set_workspace_store(None)

        # 2. export_turnover_inr > 0 when aato_inr == 0.00 must hard-block
        zero_aato_exp = evaluate_govt_schemes(
            growth.model_copy(
                update={"aato_inr": Decimal("0.00"), "export_turnover_inr": Decimal("500000.00")}
            )
        )
        self.assertEqual(zero_aato_exp.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("EXPORT_TURNOVER_EXCEEDS_AATO", {e.code for e in zero_aato_exp.exceptions})

        # 3. GSTR-9/9C over 365d horizon uses current FY turnover (aato_inr) for FY 2026-27
        cal_365 = build_compliance_calendar(
            growth.model_copy(
                update={
                    "as_of_date": date(2027, 1, 15),
                    "horizon_days": 365,
                    "prior_fy_turnover_inr": Decimal("15000000.00"),
                    "aato_inr": Decimal("60000000.00"),
                }
            )
        )
        g9 = [d for d in cal_365.deadlines if d.form_code in {"GSTR-9", "GSTR-9C"}]
        self.assertEqual({d.form_code for d in g9}, {"GSTR-9", "GSTR-9C"})

        # 4. Prior-FY ITR still appears if prior_fy_turnover_inr > 0 even when aato_inr == 0.00
        itr_zero_aato = build_compliance_calendar(
            self._sample_profile("sole_prop_under_1cr").model_copy(
                update={
                    "as_of_date": date(2026, 7, 1),
                    "horizon_days": 45,
                    "prior_fy_turnover_inr": Decimal("6500000.00"),
                    "aato_inr": Decimal("0.00"),
                }
            )
        )
        self.assertTrue(any(d.form_code == "ITR Filing" for d in itr_zero_aato.deadlines))

        # 5. OPC is eligible for DPIIT Startup India & Services-only threshold is Rs 20L in MH
        opc_schemes = evaluate_govt_schemes(growth.model_copy(update={"entity_type": EntityType.OPC}))
        dpiit_opc = [s for s in opc_schemes.schemes if s.scheme_id == "SCHEME_DPIIT_STARTUP_INDIA"][0]
        self.assertEqual(dpiit_opc.status, SchemeEligibilityStatus.PARTIALLY_ELIGIBLE_CONDITIONS)

        svc_25l = build_compliance_calendar(
            ComplianceProfileRequest(
                brand_name="Design Co",
                entity_type=EntityType.PROPRIETORSHIP,
                brand_state="MH",
                brand_gstin="",
                product_category="brand_design_services",
                activity_model=BusinessActivityModel.SERVICES_ONLY,
                prior_fy_turnover_inr=Decimal("2500000.00"),
                aato_inr=Decimal("2500000.00"),
                gst_registered=False,
                ships_interstate=False,
                sells_on_marketplace=False,
                exports_goods=False,
                export_turnover_inr=Decimal("0.00"),
                uses_foreign_saas_usd=False,
                runs_meta_india_ads=False,
                buys_from_micro_small_vendors=False,
            )
        )
        self.assertEqual(svc_25l.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("GST_REGISTRATION_MANDATORY", {e.code for e in svc_25l.exceptions})


if __name__ == "__main__":
    unittest.main()
