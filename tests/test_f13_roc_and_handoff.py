"""Unit & API integration tests for F13: ROC Compliance Data Room, DIR-3 KYC & 0%-Commission CA/CS Handoff."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.roc_dataroom import (
    build_ca_cs_data_room_handoff,
    evaluate_dir3_kyc,
    evaluate_roc_compliance,
    load_sample_roc_bundle,
)
from src.schema import (
    CACSHandoffRequest,
    DINStatus,
    Dir3KycRequest,
    DirectorKYCRecord,
    EntityType,
    PractitionerRole,
    ROCComplianceRequest,
    SafeEndState,
)

ZERO = Decimal("0.00")


class TestF13ROCCompliance(unittest.TestCase):
    def test_pvt_ltd_traps_clean_and_non_small_mgt7(self) -> None:
        b = load_sample_roc_bundle()
        traps = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(b["presets"]["pvt_ltd_growth_traps"])
        )
        self.assertEqual(traps.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(traps.is_small_company)
        self.assertEqual(traps.annual_return_form, "MGT-7A")
        # AOC-4 46d (Rs 4,600) + MGT-7A 16d (Rs 1,600) = Rs 6,200 uncapped Sec 403 fee
        self.assertEqual(traps.total_accrued_late_fee_inr, Decimal("6200.00"))
        self.assertEqual(traps.overdue_forms_count, 3)  # AOC-4, MGT-7A, MSME-1 (Oct 31)
        codes = {ex.code for ex in traps.exceptions}
        self.assertIn("ROC_AOC4_OVERDUE_UNCAPPED_FEE", codes)
        self.assertIn("ROC_MGT7_OVERDUE_UNCAPPED_FEE", codes)
        self.assertIn("MSME1_OVERDUE_OR_REQUIRED_45DAY", codes)

        clean = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(b["presets"]["pvt_ltd_clean_all_filed"])
        )
        self.assertEqual(clean.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(clean.total_accrued_late_fee_inr, ZERO)

        # Non-small company (> Rs 10 Cr paid-up): MGT-7 + 4 Board Meetings required
        large_co = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(
                {
                    **b["presets"]["pvt_ltd_clean_all_filed"],
                    "paid_up_capital_inr": "110000000.00",
                    "board_meetings_held_in_cy": 2,
                }
            )
        )
        self.assertFalse(large_co.is_small_company)
        self.assertEqual(large_co.annual_return_form, "MGT-7")
        self.assertEqual(large_co.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(
            any(ex.code == "BOARD_MEETINGS_SHORTFALL_SEC173" for ex in large_co.exceptions)
        )

    def test_opc_llp_rule24_proprietorship_and_inc20a(self) -> None:
        b = load_sample_roc_bundle()

        # OPC Sep 27 AOC-4 & single-director exemption
        opc = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(
                {
                    **b["presets"]["pvt_ltd_clean_all_filed"],
                    "entity_type": EntityType.OPC.value,
                    "director_count": 1,
                    "board_meetings_held_in_cy": 0,
                }
            )
        )
        self.assertEqual(opc.safe_end_state, SafeEndState.AUTO_VERIFIED)
        aoc = [f for f in opc.filings if f.form_code == "AOC-4"][0]
        self.assertEqual(aoc.due_date, date(2026, 9, 27))

        # Sole Proprietorship -> ROC not applicable
        prop = evaluate_roc_compliance(
            ROCComplianceRequest(
                brand_name="Aarav D2C",
                entity_type=EntityType.PROPRIETORSHIP,
                cin_or_llpin="",
            )
        )
        self.assertEqual(prop.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(prop.roc_applicable)

        # LLP Rule 24 audit exempt vs mandatory (> Rs 40L)
        llp_ex = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(b["presets"]["llp_audit_exempt"])
        )
        self.assertEqual(llp_ex.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(llp_ex.llp_statutory_audit_required)

        llp_aud = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(
                {**b["presets"]["llp_audit_exempt"], "turnover_inr": "5500000.00"}
            )
        )
        self.assertTrue(llp_aud.llp_statutory_audit_required)

        # New Pvt Ltd INC-20A overdue (> 180 days) & invalid CIN block
        inc_ov = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(b["presets"]["new_pvt_ltd_inc20a_overdue"])
        )
        self.assertEqual(inc_ov.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(any(ex.code == "INC20A_OVERDUE_CRITICAL" for ex in inc_ov.exceptions))

        bad_cin = evaluate_roc_compliance(
            ROCComplianceRequest(
                entity_type=EntityType.PRIVATE_LIMITED,
                cin_or_llpin="BAD-CIN-123",
            )
        )
        self.assertEqual(bad_cin.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(any(ex.code == "INVALID_CIN_OR_LLPIN" for ex in bad_cin.exceptions))


class TestF13Dir3KycAndZeroCommHandoff(unittest.TestCase):
    def test_dir3_kyc_triennial_and_30day_event(self) -> None:
        b = load_sample_roc_bundle()
        res_trap = evaluate_dir3_kyc(Dir3KycRequest.model_validate(b["dir3_kyc_default"]))
        self.assertEqual(res_trap.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(res_trap.total_reactivation_fee_exposure_inr, Decimal("5000.00"))
        self.assertEqual(res_trap.evaluations[0].next_triennial_due_date, date(2028, 6, 30))
        self.assertTrue(any(ex.code == "DIR3_EVENT_30DAY_OVERDUE" for ex in res_trap.exceptions))

        # Mark event filed -> clean AUTO_VERIFIED
        clean_req = dict(b["dir3_kyc_default"])
        clean_req["directors"] = [{**d, "event_update_filed": True} for d in clean_req["directors"]]
        res_clean = evaluate_dir3_kyc(Dir3KycRequest.model_validate(clean_req))
        self.assertEqual(res_clean.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(res_clean.total_reactivation_fee_exposure_inr, ZERO)

        # Invalid 8-digit DIN & deactivated DIN
        bad_din = evaluate_dir3_kyc(
            Dir3KycRequest(
                directors=[DirectorKYCRecord(din="1234", director_name="Bad DIN")]
            )
        )
        self.assertEqual(bad_din.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)

        deact = evaluate_dir3_kyc(
            Dir3KycRequest(
                directors=[
                    DirectorKYCRecord(
                        din="09451234",
                        director_name="Inactive Dir",
                        din_status=DINStatus.DEACTIVATED_NON_FILING,
                    )
                ]
            )
        )
        self.assertEqual(deact.total_reactivation_fee_exposure_inr, Decimal("5000.00"))

    def test_ca_cs_zero_commission_and_sec144_firewalls(self) -> None:
        b = load_sample_roc_bundle()
        base = {**b["handoff_default"], "include_workspace_books": False}

        clean = build_ca_cs_data_room_handoff(CACSHandoffRequest.model_validate(base))
        self.assertEqual(clean.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(clean.ethics_compliant)
        self.assertTrue(clean.auditor_independent_sec144)
        self.assertEqual(clean.platform_commission_inr, ZERO)
        self.assertEqual(len(clean.bundle_sha256), 64)
        self.assertEqual(len(clean.documents), 6)

        # Commission prohibited
        comm_bad = build_ca_cs_data_room_handoff(
            CACSHandoffRequest.model_validate({**base, "platform_commission_pct": "15.00"})
        )
        self.assertEqual(comm_bad.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(
            any(ex.code == "ICAI_COMMISSION_PROHIBITION_BLOCK" for ex in comm_bad.exceptions)
        )

        # Star ratings / bidding prohibited
        sol_bad = build_ca_cs_data_room_handoff(
            CACSHandoffRequest.model_validate(
                {**base, "includes_star_ratings_or_rankings": True, "lemon_collects_professional_fee": True}
            )
        )
        self.assertEqual(sol_bad.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(
            any(ex.code == "PROFESSIONAL_SOLICITATION_OR_ESCROW_BLOCK" for ex in sol_bad.exceptions)
        )

        # Sec 144 statutory auditor cannot do bookkeeping
        sec144_bad = build_ca_cs_data_room_handoff(
            CACSHandoffRequest.model_validate(
                {**base, "same_firm_provides_bookkeeping_and_audit": True}
            )
        )
        self.assertEqual(sec144_bad.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(
            any(ex.code == "SEC_144_AUDITOR_INDEPENDENCE_VIOLATION" for ex in sec144_bad.exceptions)
        )

        # Invalid ICAI membership no & CS ACS/FCS validation
        bad_mem = build_ca_cs_data_room_handoff(
            CACSHandoffRequest.model_validate({**base, "practitioner_membership_no": "ABC"})
        )
        self.assertEqual(bad_mem.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)

        cs_ok = build_ca_cs_data_room_handoff(
            CACSHandoffRequest.model_validate(
                {
                    **base,
                    "practitioner_role": PractitionerRole.PRACTISING_CS.value,
                    "practitioner_membership_no": "FCS9876",
                }
            )
        )
        self.assertEqual(cs_ok.safe_end_state, SafeEndState.AUTO_VERIFIED)


class TestF13RestApiAndUI(unittest.TestCase):
    def test_f13_api_sqlite_audit_and_ui_policy_isolation(self) -> None:
        b = load_sample_roc_bundle()
        kyc_clean = dict(b["dir3_kyc_default"])
        kyc_clean["directors"] = [{**d, "event_update_filed": True} for d in kyc_clean["directors"]]

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "lemon_f13_test.db")
            set_workspace_store(store)
            try:
                client = TestClient(app)
                r_home = client.get("/")
                r_sample = client.get("/api/v1/roc/sample-bundle")
                r_roc = client.post(
                    "/api/v1/roc/evaluate", json=b["presets"]["pvt_ltd_clean_all_filed"]
                )
                r_kyc = client.post("/api/v1/roc/dir3-kyc", json=kyc_clean)
                r_hand = client.post("/api/v1/roc/ca-handoff", json=b["handoff_default"])
                r_bad = client.post(
                    "/api/v1/roc/ca-handoff",
                    json={**b["handoff_default"], "platform_commission_pct": "10.00"},
                )
                ws = store.get_workspace_state()
            finally:
                set_workspace_store(None)

        self.assertEqual(r_home.status_code, 200)
        self.assertIn('id="root"', r_home.text)
        shopify_tsx = (
            Path(__file__).resolve().parents[1]
            / "frontend"
            / "src"
            / "features"
            / "setup"
            / "ShopifyConnectSection.tsx"
        )
        self.assertTrue(shopify_tsx.exists())
        self.assertNotIn("razorpay", shopify_tsx.read_text(encoding="utf-8").lower())

        self.assertEqual(r_sample.status_code, 200)
        self.assertEqual(r_roc.status_code, 200)
        self.assertEqual(r_kyc.status_code, 200)
        self.assertEqual(r_hand.status_code, 200)
        self.assertEqual(r_bad.status_code, 422)

        actions = {ev.action for ev in ws.audit_events}
        self.assertIn("roc_compliance_verified", actions)
        self.assertIn("dir3_kyc_verified", actions)
        self.assertIn("ca_cs_dataroom_packaged", actions)


if __name__ == "__main__":
    unittest.main()
