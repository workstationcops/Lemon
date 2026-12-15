"""Unit and API tests for Feature F07: Free Launch Toolkit (Udyam, REG-01, Pricing, Trademark)."""

from __future__ import annotations

import unittest
from decimal import Decimal

from fastapi.testclient import TestClient

from src.api.main import app
from src.engine.launch_toolkit import (
    check_trademark_precheck,
    evaluate_reg01_preflight,
    evaluate_udyam_advisor,
    simulate_launch_pricing,
)
from src.schema import (
    BusinessActivityModel,
    EntityType,
    LaunchPricingSKUInput,
    LaunchPricingSimRequest,
    MSMETier,
    PremisesType,
    Reg01PreFlightRequest,
    SafeEndState,
    TrademarkPreCheckRequest,
    UdyamAdvisorRequest,
)


class TestF07LaunchToolkit(unittest.TestCase):
    def test_udyam_apr_2025_limits_trader_trap_and_tm_savings(self) -> None:
        # 1. Apparel own-design Pvt Ltd: Micro tier, 14101 + secondary 47912, saves Rs 9,000 on 2 classes
        res_apparel = evaluate_udyam_advisor(
            UdyamAdvisorRequest(
                entity_type=EntityType.PRIVATE_LIMITED,
                category_key="apparel",
                activity_model=BusinessActivityModel.CONTRACT_JOB_WORK_OWN_DESIGN,
                plant_machinery_investment_inr=Decimal("25000000.00"),
                annual_turnover_inr=Decimal("100000000.00"),
                plans_trademark_filing=True,
                planned_tm_classes=2,
            )
        )
        self.assertEqual(res_apparel.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(res_apparel.msme_tier, MSMETier.MICRO)
        self.assertEqual(res_apparel.recommended_primary_nic.nic_5digit, "14101")
        self.assertEqual(res_apparel.recommended_secondary_nics[0].nic_5digit, "47912")
        self.assertTrue(res_apparel.msme_samadhaan_eligible)
        self.assertTrue(res_apparel.sec_43bh_eligible)
        self.assertEqual(res_apparel.tm_fee_without_udyam_inr, Decimal("18000.00"))
        self.assertEqual(res_apparel.tm_fee_with_udyam_inr, Decimal("9000.00"))
        self.assertEqual(res_apparel.tm_fee_savings_inr, Decimal("9000.00"))
        self.assertTrue(res_apparel.udyam_before_tm_recommended)

        # 2. Small tier boundary & Medium tier Sec 43B(h) exclusion
        res_small = evaluate_udyam_advisor(
            UdyamAdvisorRequest(
                plant_machinery_investment_inr=Decimal("30000000.00"),
                annual_turnover_inr=Decimal("500000000.00"),
            )
        )
        self.assertEqual(res_small.msme_tier, MSMETier.SMALL)
        self.assertTrue(res_small.sec_43bh_eligible)

        res_medium = evaluate_udyam_advisor(
            UdyamAdvisorRequest(
                plant_machinery_investment_inr=Decimal("300000000.00"),
                annual_turnover_inr=Decimal("2000000000.00"),
            )
        )
        self.assertEqual(res_medium.msme_tier, MSMETier.MEDIUM)
        self.assertTrue(res_medium.msme_samadhaan_eligible)
        self.assertFalse(res_medium.sec_43bh_eligible)

        res_large = evaluate_udyam_advisor(
            UdyamAdvisorRequest(
                plant_machinery_investment_inr=Decimal("1000000.00"),
                annual_turnover_inr=Decimal("5500000000.00"),
            )
        )
        self.assertEqual(res_large.msme_tier, MSMETier.LARGE_NOT_MSME)
        self.assertEqual(res_large.safe_end_state, SafeEndState.NEEDS_REVIEW)

        # 3. Pure Online Reseller Trap (NIC 47912 -> Samadhaan False & Sec 43B(h) False)
        res_trader = evaluate_udyam_advisor(
            UdyamAdvisorRequest(
                entity_type=EntityType.PRIVATE_LIMITED,
                category_key="apparel",
                activity_model=BusinessActivityModel.PURE_RESELLING_TRADING,
            )
        )
        self.assertEqual(res_trader.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(res_trader.trader_only_trap)
        self.assertEqual(res_trader.recommended_primary_nic.nic_5digit, "47912")
        self.assertFalse(res_trader.msme_samadhaan_eligible)
        self.assertFalse(res_trader.sec_43bh_eligible)

        # 4. Proprietorship honest TM savings (Rs 0) & negative hard block
        res_prop = evaluate_udyam_advisor(
            UdyamAdvisorRequest(entity_type=EntityType.PROPRIETORSHIP, planned_tm_classes=2)
        )
        self.assertEqual(res_prop.tm_fee_savings_inr, Decimal("0.00"))
        self.assertFalse(res_prop.udyam_before_tm_recommended)

        res_bad = evaluate_udyam_advisor(
            UdyamAdvisorRequest(
                category_key="unknown_xyz",
                annual_turnover_inr=Decimal("-100.00"),
            )
        )
        self.assertEqual(res_bad.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)

    def test_reg01_cbic_03_2025_rules(self) -> None:
        clean = evaluate_reg01_preflight(
            Reg01PreFlightRequest(
                entity_type=EntityType.PRIVATE_LIMITED,
                brand_state="MH",
                premises_type=PremisesType.RENTED,
                pan_number="AABCL1234C",
                utility_bill_age_days=22,
            )
        )
        self.assertEqual(clean.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(clean.readiness_score_pct, 100)
        self.assertTrue(clean.gst_registration_mandatory)
        self.assertEqual(clean.physical_verification_risk, "low")

        # Owner name mismatch -> HARD_INTEGRITY_BLOCK
        mismatch = evaluate_reg01_preflight(
            Reg01PreFlightRequest(
                premises_type=PremisesType.CONSENT_FAMILY,
                owner_name_matches_utility_bill=False,
            )
        )
        self.assertEqual(mismatch.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(
            any(e.code == "OWNER_NAME_MISMATCH_REG03_RISK" for e in mismatch.exceptions)
        )

        # Virtual office + stale 90-day bill + unlinked Aadhaar + missing DSC -> NEEDS_REVIEW high risk
        virtual_risk = evaluate_reg01_preflight(
            Reg01PreFlightRequest(
                entity_type=EntityType.PRIVATE_LIMITED,
                premises_type=PremisesType.COWORKING_VIRTUAL,
                utility_bill_age_days=90,
                has_head_lease_or_operator_noc=False,
                aadhaar_mobile_linked=False,
                has_director_class3_dsc=False,
            )
        )
        self.assertEqual(virtual_risk.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(virtual_risk.physical_verification_risk, "high")
        codes = {e.code for e in virtual_risk.exceptions}
        self.assertTrue(
            {
                "STALE_UTILITY_BILL_REG03_RISK",
                "COWORKING_HEAD_LEASE_MISSING",
                "COWORKING_PHYSICAL_VERIFICATION_RISK",
                "RULE_8_4A_GSK_BIOMETRIC_REQUIRED",
                "RULE_26_1_CLASS3_DSC_REQUIRED",
            }.issubset(codes)
        )

        # Invalid PAN -> HARD_INTEGRITY_BLOCK
        bad_pan = evaluate_reg01_preflight(Reg01PreFlightRequest(pan_number="BADPAN"))
        self.assertEqual(bad_pan.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)

    def test_launch_pricing_simulator_coupon_cliff_and_dead_zone(self) -> None:
        sim = simulate_launch_pricing(
            LaunchPricingSimRequest(
                seller_state="MH",
                buyer_state="KA",
                skus=[
                    LaunchPricingSKUInput(
                        sku="LMN-TEE-01",
                        product_name="Organic Tee",
                        mrp_inclusive=Decimal("1499.00"),
                        discount_pct=Decimal("10.00"),
                        monthly_units=200,
                    ),
                    LaunchPricingSKUInput(
                        sku="LMN-HDY-02",
                        product_name="Dead-Zone Hoodie",
                        mrp_inclusive=Decimal("2799.00"),
                        monthly_units=80,
                    ),
                    LaunchPricingSKUInput(
                        sku="LMN-JKT-03",
                        product_name="Festive Jacket",
                        mrp_inclusive=Decimal("2999.00"),
                        discount_pct=Decimal("15.00"),
                        monthly_units=100,
                    ),
                ],
            )
        )
        self.assertEqual(sim.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(sim.clean_skus_count, 1)
        self.assertEqual(sim.flagged_skus_count, 2)
        self.assertEqual(sim.sku_results[0].legal_gst_rate_pct, 5)
        self.assertTrue(sim.sku_results[1].in_mrp_dead_zone)
        self.assertEqual(sim.sku_results[1].recommended_safe_mrp, Decimal("2625.00"))
        self.assertTrue(sim.sku_results[2].coupon_cliff_triggered)
        self.assertEqual(sim.sku_results[2].over_tax_risk_per_unit, Decimal("267.46"))
        self.assertEqual(sim.total_monthly_over_tax_leak, Decimal("26746.00"))

        # Discount >= MRP or negative MRP -> HARD_INTEGRITY_BLOCK
        bad_sim = simulate_launch_pricing(
            LaunchPricingSimRequest(
                skus=[
                    LaunchPricingSKUInput(
                        sku="BAD-1",
                        product_name="Bad SKU",
                        mrp_inclusive=Decimal("1000.00"),
                        discount_pct=Decimal("100.00"),
                    )
                ]
            )
        )
        self.assertEqual(bad_sim.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)

    def test_trademark_precheck_classes_fees_sec9_and_phonetic_conflicts(self) -> None:
        zarra = check_trademark_precheck(
            TrademarkPreCheckRequest(
                brand_name="Zarra Studio",
                category_keys=["apparel"],
                include_class_35_retail=True,
                entity_type=EntityType.PRIVATE_LIMITED,
                has_udyam_or_dpiit=False,
            )
        )
        self.assertEqual(zarra.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual([c.class_number for c in zarra.suggested_classes], [25, 35])
        self.assertEqual(zarra.total_govt_fee_inr, Decimal("18000.00"))
        self.assertEqual(zarra.potential_udyam_savings_inr, Decimal("9000.00"))
        self.assertTrue(any(h.existing_mark == "ZARA" and h.risk_level == "high" for h in zarra.conflicts))

        nyka = check_trademark_precheck(
            TrademarkPreCheckRequest(
                brand_name="Nyka Beauty",
                category_keys=["skincare_cosmetics"],
                entity_type=EntityType.PROPRIETORSHIP,
            )
        )
        self.assertEqual(nyka.govt_fee_per_class_inr, Decimal("4500.00"))
        self.assertEqual(nyka.potential_udyam_savings_inr, Decimal("0.00"))
        self.assertTrue(any(h.existing_mark == "NYKAA" for h in nyka.conflicts))

        sec9 = check_trademark_precheck(
            TrademarkPreCheckRequest(
                brand_name="Pure Cotton India",
                category_keys=["apparel"],
                has_udyam_or_dpiit=True,
            )
        )
        self.assertTrue(sec9.section_9_generic_risk)
        self.assertEqual(sec9.safe_end_state, SafeEndState.NEEDS_REVIEW)

        clean = check_trademark_precheck(
            TrademarkPreCheckRequest(
                brand_name="KoraVibe",
                category_keys=["apparel"],
                has_udyam_or_dpiit=True,
                competitor_marks=["VibeLoom"],
            )
        )
        self.assertEqual(clean.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(clean.conflicts, ())
        self.assertEqual(clean.total_govt_fee_inr, Decimal("9000.00"))

        custom_hit = check_trademark_precheck(
            TrademarkPreCheckRequest(
                brand_name="KoraVibe",
                category_keys=["apparel"],
                competitor_marks=["KoraVybe"],
            )
        )
        self.assertEqual(custom_hit.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(custom_hit.conflicts[0].existing_mark, "KoraVybe")

    def test_launch_toolkit_rest_apis_and_zero_500_guards(self) -> None:
        client = TestClient(app)

        r_home = client.get("/")
        self.assertEqual(r_home.status_code, 200)
        self.assertIn('id="root"', r_home.text)

        r_cat = client.get("/api/v1/launch/catalogs")
        self.assertEqual(r_cat.status_code, 200)
        self.assertGreaterEqual(len(r_cat.json()["udyam_categories"]), 10)

        r_bundle = client.get("/api/v1/launch/sample-bundle")
        self.assertEqual(r_bundle.status_code, 200)
        bundle = r_bundle.json()

        r_udyam = client.post("/api/v1/launch/udyam-advisor", json=bundle["udyam_default"])
        self.assertEqual(r_udyam.status_code, 200)
        self.assertEqual(r_udyam.json()["tm_fee_savings_inr"], "9000.00")

        r_reg = client.post("/api/v1/launch/reg01-preflight", json=bundle["reg01_default"])
        self.assertEqual(r_reg.status_code, 200)
        self.assertEqual(r_reg.json()["readiness_score_pct"], 100)

        r_sim = client.post("/api/v1/launch/pricing-sim", json=bundle["pricing_default"])
        self.assertEqual(r_sim.status_code, 422)
        self.assertEqual(r_sim.json()["result"]["total_monthly_over_tax_leak"], "26746.00")

        r_tm = client.post("/api/v1/launch/trademark-check", json=bundle["trademark_default"])
        self.assertEqual(r_tm.status_code, 422)
        self.assertEqual(r_tm.json()["result"]["potential_udyam_savings_inr"], "9000.00")

        # Extreme negative / blank inputs must return 422, NEVER HTTP 500
        r_ext = client.post(
            "/api/v1/launch/udyam-advisor",
            json={"annual_turnover_inr": "-1e300"},
        )
        self.assertEqual(r_ext.status_code, 422)
        r_blank_tm = client.post(
            "/api/v1/launch/trademark-check",
            json={"brand_name": "   ", "category_keys": ["apparel"]},
        )
        self.assertEqual(r_blank_tm.status_code, 422)

    def test_qa_regressions_spaced_marks_state_thresholds_and_subpaisa(self) -> None:
        # 1. Spaced/phonetic marks against concatenated FABINDIA & past-participle SOULED STORE
        fab = check_trademark_precheck(
            TrademarkPreCheckRequest(brand_name="Phab India", category_keys=["apparel"])
        )
        self.assertEqual(fab.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(any(h.existing_mark == "FABINDIA" for h in fab.conflicts))

        sool = check_trademark_precheck(
            TrademarkPreCheckRequest(brand_name="Sool Store", category_keys=["apparel"])
        )
        self.assertEqual(sool.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(any(h.existing_mark == "SOULED STORE" for h in sool.conflicts))

        # 2. Compound D2C descriptive tokens trigger Section 9 generic risk
        for generic_name, cat in (
            ("Pure Skincare India", "skincare_cosmetics"),
            ("Best Pet Food", "pet_care"),
        ):
            res = check_trademark_precheck(
                TrademarkPreCheckRequest(brand_name=generic_name, category_keys=[cat])
            )
            self.assertTrue(res.section_9_generic_risk, generic_name)
            self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)

        # 3. CGST Sec 22 state-specific goods thresholds (Rs 10L MN/TR/MZ/NL, Rs 20L TS/UK, Rs 40L MH)
        ts_25l = evaluate_reg01_preflight(
            Reg01PreFlightRequest(
                brand_state="TS",
                expected_annual_turnover_inr=Decimal("2500000.00"),
                ships_interstate=False,
                sells_on_marketplace=False,
                uses_foreign_saas_usd=False,
            )
        )
        self.assertTrue(ts_25l.gst_registration_mandatory)
        self.assertTrue(any("20,00,000" in r for r in ts_25l.mandatory_reasons))

        mn_12l = evaluate_reg01_preflight(
            Reg01PreFlightRequest(
                brand_state="MN",
                expected_annual_turnover_inr=Decimal("1200000.00"),
                ships_interstate=False,
                sells_on_marketplace=False,
                uses_foreign_saas_usd=False,
            )
        )
        self.assertTrue(mn_12l.gst_registration_mandatory)

        mh_25l = evaluate_reg01_preflight(
            Reg01PreFlightRequest(
                brand_state="MH",
                expected_annual_turnover_inr=Decimal("2500000.00"),
                ships_interstate=False,
                sells_on_marketplace=False,
                uses_foreign_saas_usd=False,
            )
        )
        self.assertFalse(mh_25l.gst_registration_mandatory)

        # 4. Sub-paisa MRP 0.001 must return HARD_INTEGRITY_BLOCK
        sub_paisa = simulate_launch_pricing(
            LaunchPricingSimRequest(
                skus=[
                    LaunchPricingSKUInput(
                        sku="TINY-1",
                        product_name="Sub-Paisa SKU",
                        mrp_inclusive=Decimal("0.001"),
                    )
                ]
            )
        )
        self.assertEqual(sub_paisa.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)


if __name__ == "__main__":
    unittest.main()
