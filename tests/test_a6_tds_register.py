"""Golden unit, SQLite, export & API tests for Sprint A6: full Indian D2C TDS register."""

from __future__ import annotations

import csv
import io
import sqlite3
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.migrations import LATEST_SCHEMA_VERSION, get_schema_version
from src.db.store import WorkspaceStore
from src.engine.tds import (
    calculate_tds,
    check_meta_ads_and_tds,
    derive_vendor_key,
    indian_fy_for_date,
    indian_quarter_for_date,
    normalize_indian_fy,
    normalize_tds_quarter,
    normalize_tds_section_code,
    threshold_bucket_for_section,
    validate_pan,
)
from src.export.tds_register import (
    _sanitize_csv_cell,
    build_challan_281_rows,
    build_tds_register_export,
    export_challan_281_csv,
    export_form_26q_working_csv,
    export_form_27q_review_csv,
    fy_to_assessment_year,
)
from src.schema import (
    CompanyCreateRequest,
    EntityType,
    MetaTDSVendorKind,
    SafeEndState,
    TDSCheckRequest,
    TDSDeducteeType,
    TDSRegisterCreateRequest,
    TDSSection,
)

ZERO = Decimal("0.00")


def _req(**kwargs):
    defaults = {
        "entity_type": EntityType.PRIVATE_LIMITED,
        "prior_fy_turnover_inr": Decimal("15000000.00"),
        "vendor_kind": MetaTDSVendorKind.DOMESTIC_AGENCY,
        "invoice_date": date(2026, 12, 14),
        "invoice_taxable_inr": Decimal("50000.00"),
    }
    defaults.update(kwargs)
    return calculate_tds(TDSCheckRequest(**defaults))


def _reg(**kwargs):
    defaults = {
        "section": TDSSection.SEC_194C,
        "vendor_name": "Acme Packaging Pvt Ltd",
        "vendor_pan": "AABCP1234C",
        "deductee_type": TDSDeducteeType.COMPANY,
        "invoice_date": date(2026, 12, 14),
        "invoice_taxable_inr": Decimal("50000.00"),
    }
    defaults.update(kwargs)
    return TDSRegisterCreateRequest(**defaults)


class TestA6TDSHelpers(unittest.TestCase):
    def test_pan_vendor_key_fy_quarter_and_bucket_helpers(self) -> None:
        self.assertTrue(validate_pan("AABCL1234C"))
        self.assertFalse(validate_pan("aabcl1234c"))
        self.assertFalse(validate_pan("AABCL1234"))
        self.assertFalse(validate_pan("12345ABCDE"))

        key_pan, pan = derive_vendor_key("Some Vendor", "AABCL1234C", "")
        self.assertEqual((key_pan, pan), ("PAN:AABCL1234C", "AABCL1234C"))
        key_gstin, pan2 = derive_vendor_key("GST Vendor", "", "27AABCL1234C1Z4")
        self.assertEqual((key_gstin, pan2), ("PAN:AABCL1234C", "AABCL1234C"))
        key_name, pan3 = derive_vendor_key("  Sharma & Sons  Logistics ", "", "")
        self.assertEqual((key_name, pan3), ("NAME:SHARMA_SONS_LOGISTICS", ""))
        self.assertEqual(
            derive_vendor_key("  ", "", ""),
            ("NAME:UNKNOWN", ""),
        )

        self.assertEqual(indian_fy_for_date(date(2026, 12, 14)), "2026-27")
        self.assertEqual(indian_fy_for_date(date(2026, 4, 1)), "2026-27")
        self.assertEqual(indian_fy_for_date(date(2026, 3, 31)), "2025-26")
        self.assertEqual(indian_fy_for_date(date(2027, 3, 20)), "2026-27")
        self.assertEqual(indian_quarter_for_date(date(2026, 4, 1)), "Q1")
        self.assertEqual(indian_quarter_for_date(date(2026, 8, 15)), "Q2")
        self.assertEqual(indian_quarter_for_date(date(2026, 12, 14)), "Q3")
        self.assertEqual(indian_quarter_for_date(date(2027, 3, 20)), "Q4")

        self.assertEqual(threshold_bucket_for_section(TDSSection.SEC_194C), "194C")
        self.assertEqual(threshold_bucket_for_section(TDSSection.SEC_194O), "194O")
        self.assertEqual(threshold_bucket_for_section(TDSSection.SEC_194H), "194H")
        self.assertEqual(threshold_bucket_for_section(TDSSection.SEC_194J_TECH), "194J_TECH")
        self.assertEqual(threshold_bucket_for_section(TDSSection.SEC_194J_PROF), "194J_PROF")
        self.assertEqual(
            threshold_bucket_for_section(TDSSection.SEC_194J_DIRECTOR), "194J_DIRECTOR"
        )
        self.assertEqual(threshold_bucket_for_section(TDSSection.SEC_194I_PLANT), "194I")
        self.assertEqual(threshold_bucket_for_section(TDSSection.SEC_194I_LAND), "194I")
        self.assertEqual(threshold_bucket_for_section(TDSSection.SEC_194Q), "194Q")
        self.assertEqual(threshold_bucket_for_section(TDSSection.SEC_195), "195")
        self.assertEqual(fy_to_assessment_year("2026-27"), "2027-28")

        self.assertEqual(normalize_indian_fy(" 2026-27 "), "2026-27")
        self.assertEqual(normalize_indian_fy(""), "")
        with self.assertRaises(ValueError):
            normalize_indian_fy('2026-27"; filename="evil.exe')
        with self.assertRaises(ValueError):
            normalize_indian_fy("2026-28")
        self.assertEqual(normalize_tds_quarter("q3"), "Q3")
        self.assertEqual(normalize_tds_quarter(""), "")
        with self.assertRaises(ValueError):
            normalize_tds_quarter("Q9")
        self.assertEqual(normalize_tds_section_code("194j"), "194J")
        self.assertEqual(normalize_tds_section_code(""), "")
        with self.assertRaises(ValueError):
            normalize_tds_section_code("194Z")


class TestA6TDSEngine(unittest.TestCase):
    def test_sec_194c_rates_thresholds_catchup_sole_prop_meta_206aa_march(self) -> None:
        ind = _req(
            section=TDSSection.SEC_194C,
            deductee_type=TDSDeducteeType.INDIVIDUAL_HUF,
            invoice_taxable_inr=Decimal("50000.00"),
        )
        self.assertEqual(ind.tds_rate, Decimal("0.01"))
        self.assertEqual(ind.tds_amount, Decimal("500.00"))
        self.assertEqual(ind.total_tds_payable, Decimal("500.00"))
        self.assertEqual(ind.challan_281_major_head, "0021")
        self.assertEqual(ind.section_code, "194C")
        self.assertEqual(ind.challan_281_section_code, "94C")
        self.assertEqual(ind.tds_deposit_due_date, date(2027, 1, 7))
        self.assertEqual(ind.net_payable_to_vendor, Decimal("58500.00"))

        company = _req(section=TDSSection.SEC_194C, deductee_type=TDSDeducteeType.COMPANY)
        self.assertEqual(company.tds_rate, Decimal("0.02"))
        self.assertEqual(company.tds_amount, Decimal("1000.00"))
        self.assertEqual(company.challan_281_major_head, "0020")

        single_below = _req(
            section=TDSSection.SEC_194C,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("30000.00"),
        )
        self.assertEqual(single_below.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(single_below.tds_applicable)
        self.assertEqual(single_below.tds_amount, ZERO)

        crossing = _req(
            section=TDSSection.SEC_194C,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("35000.00"),
            fy_cumulative_spend_inr=Decimal("75000.00"),
        )
        self.assertEqual(crossing.tds_amount, Decimal("700.00"))
        self.assertEqual(crossing.prior_spend_catchup_tds, Decimal("1500.00"))
        self.assertEqual(crossing.total_tds_payable, Decimal("2200.00"))

        prop_exempt = _req(
            entity_type=EntityType.PROPRIETORSHIP,
            prior_fy_turnover_inr=Decimal("6500000.00"),
            section=TDSSection.SEC_194C,
            invoice_taxable_inr=Decimal("150000.00"),
        )
        self.assertEqual(prop_exempt.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(prop_exempt.tds_applicable)
        self.assertEqual(
            prop_exempt.tds_section,
            "Exempt u/s 194C (Sole Prop prior-FY turnover <= Rs 1 Cr)",
        )

        prop_over = _req(
            entity_type=EntityType.PROPRIETORSHIP,
            prior_fy_turnover_inr=Decimal("15000000.00"),
            vendor_kind=MetaTDSVendorKind.META_INDIA,
            section=TDSSection.SEC_194C,
            invoice_taxable_inr=Decimal("150000.00"),
            invoice_date=date(2027, 3, 20),
        )
        self.assertTrue(prop_over.tds_applicable)
        self.assertEqual(prop_over.tds_amount, Decimal("3000.00"))
        self.assertEqual(prop_over.tds_deposit_due_date, date(2027, 4, 30))
        self.assertEqual(prop_over.form_26q_due_date, date(2027, 5, 31))
        self.assertEqual(prop_over.quarter, "Q4")
        self.assertEqual(prop_over.financial_year, "2026-27")
        self.assertEqual(prop_over.net_payable_to_vendor, prop_over.gross_invoice_inr)
        self.assertTrue(any("Sole Proprietor > Rs 1 Cr Rule" in w for w in prop_over.warnings))

        no_pan = _req(
            section=TDSSection.SEC_194C,
            deductee_type=TDSDeducteeType.INDIVIDUAL_HUF,
            vendor_pan_available=False,
            invoice_taxable_inr=Decimal("50000.00"),
        )
        self.assertEqual(no_pan.tds_rate, Decimal("0.20"))
        self.assertEqual(no_pan.tds_amount, Decimal("10000.00"))
        self.assertTrue(no_pan.sec_206aa_applied)
        self.assertTrue(any("instead of 1%" in w for w in no_pan.warnings))

        bad_pan = _req(section=TDSSection.SEC_194C, vendor_pan="BADPAN")
        self.assertEqual(bad_pan.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("Invalid 10-character PAN format", bad_pan.plain_english_summary)

        lower_pan = _req(
            section=TDSSection.SEC_194C,
            deductee_type=TDSDeducteeType.COMPANY,
            vendor_pan="aabcp1234c",
            invoice_taxable_inr=Decimal("50000.00"),
        )
        self.assertEqual(lower_pan.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(lower_pan.tds_applicable)
        self.assertEqual(lower_pan.tds_amount, Decimal("1000.00"))
        self.assertEqual(
            derive_vendor_key("Vendor", "aabcp1234c"), ("PAN:AABCP1234C", "AABCP1234C")
        )

        # Sec 194-IB reminder for exempt Sole Prop rent > Rs 50,000.
        prop_rent_warn = _req(
            entity_type=EntityType.PROPRIETORSHIP,
            prior_fy_turnover_inr=Decimal("6500000.00"),
            section=TDSSection.SEC_194I_LAND,
            invoice_taxable_inr=Decimal("60000.00"),
        )
        self.assertEqual(prop_rent_warn.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(prop_rent_warn.tds_applicable)
        self.assertTrue(any("Section 194-IB" in w for w in prop_rent_warn.warnings))
        self.assertTrue(
            any("2% w.e.f. 2024-10-01" in w for w in prop_rent_warn.warnings)
        )
        prop_rent_small = _req(
            entity_type=EntityType.PROPRIETORSHIP,
            prior_fy_turnover_inr=Decimal("6500000.00"),
            section=TDSSection.SEC_194I_LAND,
            invoice_taxable_inr=Decimal("40000.00"),
        )
        self.assertFalse(any("Section 194-IB" in w for w in prop_rent_small.warnings))

        # Backward-compatible alias delegates to the full engine.
        legacy = check_meta_ads_and_tds(
            TDSCheckRequest(
                entity_type=EntityType.PRIVATE_LIMITED,
                vendor_kind=MetaTDSVendorKind.DOMESTIC_AGENCY,
                invoice_taxable_inr=Decimal("35000.00"),
                fy_cumulative_spend_inr=Decimal("75000.00"),
                invoice_date=date(2026, 12, 14),
            )
        )
        self.assertEqual(legacy.tds_amount, Decimal("700.00"))
        self.assertEqual(legacy.prior_spend_catchup_tds, Decimal("1500.00"))

    def test_sec_194o_effective_dates_rates_thresholds_catchup_and_206aa(self) -> None:
        pre_oct = _req(
            section=TDSSection.SEC_194O,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("200000.00"),
            invoice_date=date(2024, 9, 30),
        )
        self.assertEqual(pre_oct.tds_rate, Decimal("0.01"))
        self.assertEqual(pre_oct.tds_amount, Decimal("2000.00"))
        self.assertEqual(pre_oct.section_code, "194O")
        self.assertEqual(pre_oct.challan_281_section_code, "94O")
        self.assertIn("(2020-10-01 to 2024-09-30)", pre_oct.effective_rule_note)

        post_oct = _req(
            section=TDSSection.SEC_194O,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("200000.00"),
            invoice_date=date(2024, 10, 1),
        )
        self.assertEqual(post_oct.tds_rate, Decimal("0.001"))
        self.assertEqual(post_oct.tds_amount, Decimal("200.00"))
        self.assertEqual(
            post_oct.effective_rule_note,
            "Finance (No. 2) Act 2024: 0.1% w.e.f. 2024-10-01",
        )

        ind_cross = _req(
            section=TDSSection.SEC_194O,
            deductee_type=TDSDeducteeType.INDIVIDUAL_HUF,
            invoice_taxable_inr=Decimal("100000.00"),
            fy_cumulative_spend_inr=Decimal("450000.00"),
            invoice_date=date(2026, 12, 14),
        )
        self.assertEqual(ind_cross.threshold_applied_inr, Decimal("500000.00"))
        self.assertEqual(ind_cross.tds_amount, Decimal("100.00"))
        self.assertEqual(ind_cross.prior_spend_catchup_tds, Decimal("450.00"))
        self.assertEqual(ind_cross.total_tds_payable, Decimal("550.00"))
        self.assertEqual(ind_cross.challan_281_major_head, "0021")

        ind_below = _req(
            section=TDSSection.SEC_194O,
            deductee_type=TDSDeducteeType.INDIVIDUAL_HUF,
            invoice_taxable_inr=Decimal("400000.00"),
        )
        self.assertEqual(ind_below.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(ind_below.tds_applicable)

        company_first_rupee = _req(
            section=TDSSection.SEC_194O,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("1000.00"),
        )
        self.assertTrue(company_first_rupee.tds_applicable)
        self.assertEqual(company_first_rupee.tds_amount, Decimal("1.00"))
        self.assertEqual(company_first_rupee.threshold_applied_inr, ZERO)

        no_pan_ind = _req(
            section=TDSSection.SEC_194O,
            deductee_type=TDSDeducteeType.INDIVIDUAL_HUF,
            vendor_pan_available=False,
            invoice_taxable_inr=Decimal("10000.00"),
        )
        self.assertEqual(no_pan_ind.tds_rate, Decimal("0.05"))
        self.assertEqual(no_pan_ind.tds_amount, Decimal("500.00"))
        self.assertTrue(no_pan_ind.sec_206aa_applied)
        self.assertTrue(any("instead of 0.1%" in w for w in no_pan_ind.warnings))

        pre_inception = _req(
            section=TDSSection.SEC_194O,
            invoice_taxable_inr=Decimal("100000.00"),
            invoice_date=date(2020, 9, 30),
        )
        self.assertEqual(pre_inception.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(pre_inception.tds_applicable)
        self.assertIn("2020-10-01", pre_inception.tds_section)

    def test_sec_194h_rate_and_threshold_changes_and_206aa(self) -> None:
        pre_oct = _req(
            section=TDSSection.SEC_194H,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("16000.00"),
            invoice_date=date(2024, 9, 15),
        )
        self.assertEqual(pre_oct.threshold_applied_inr, Decimal("15000.00"))
        self.assertEqual(pre_oct.tds_rate, Decimal("0.05"))
        self.assertEqual(pre_oct.tds_amount, Decimal("800.00"))

        between = _req(
            section=TDSSection.SEC_194H,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("18000.00"),
            invoice_date=date(2024, 11, 15),
        )
        self.assertEqual(between.threshold_applied_inr, Decimal("15000.00"))
        self.assertEqual(between.tds_rate, Decimal("0.02"))
        self.assertEqual(between.tds_amount, Decimal("360.00"))

        post_apr_below = _req(
            section=TDSSection.SEC_194H,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("18000.00"),
            invoice_date=date(2025, 5, 15),
        )
        self.assertEqual(post_apr_below.threshold_applied_inr, Decimal("20000.00"))
        self.assertEqual(post_apr_below.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(post_apr_below.tds_applicable)

        exact_limit = _req(
            section=TDSSection.SEC_194H,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("20000.00"),
            invoice_date=date(2025, 5, 15),
        )
        self.assertFalse(exact_limit.tds_applicable)

        crossing = _req(
            section=TDSSection.SEC_194H,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("6000.00"),
            fy_cumulative_spend_inr=Decimal("15000.00"),
            invoice_date=date(2025, 5, 15),
        )
        self.assertTrue(crossing.tds_applicable)
        self.assertEqual(crossing.tds_amount, Decimal("120.00"))
        self.assertEqual(crossing.prior_spend_catchup_tds, Decimal("300.00"))
        self.assertEqual(crossing.total_tds_payable, Decimal("420.00"))

        no_pan = _req(
            section=TDSSection.SEC_194H,
            deductee_type=TDSDeducteeType.COMPANY,
            vendor_pan_available=False,
            invoice_taxable_inr=Decimal("30000.00"),
        )
        self.assertEqual(no_pan.tds_rate, Decimal("0.20"))
        self.assertEqual(no_pan.tds_amount, Decimal("6000.00"))
        self.assertTrue(any("instead of 2%" in w for w in no_pan.warnings))

    def test_sec_194j_clauses_rates_thresholds_and_206aa(self) -> None:
        tech = _req(
            section=TDSSection.SEC_194J_TECH,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("60000.00"),
        )
        self.assertEqual(tech.tds_rate, Decimal("0.02"))
        self.assertEqual(tech.tds_amount, Decimal("1200.00"))
        self.assertEqual(tech.section_code, "194J")
        self.assertEqual(tech.section_enum, "194J_TECH")
        self.assertEqual(tech.challan_281_section_code, "94J")
        self.assertEqual(tech.threshold_applied_inr, Decimal("50000.00"))

        prof = _req(
            section=TDSSection.SEC_194J_PROF,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("60000.00"),
        )
        self.assertEqual(prof.tds_rate, Decimal("0.10"))
        self.assertEqual(prof.tds_amount, Decimal("6000.00"))
        self.assertEqual(prof.section_enum, "194J_PROF")

        director = _req(
            section=TDSSection.SEC_194J_DIRECTOR,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("5000.00"),
        )
        self.assertEqual(director.threshold_applied_inr, ZERO)
        self.assertTrue(director.tds_applicable)
        self.assertEqual(director.tds_rate, Decimal("0.10"))
        self.assertEqual(director.tds_amount, Decimal("500.00"))
        self.assertEqual(director.section_enum, "194J_DIRECTOR")

        pre_apr_2025 = _req(
            section=TDSSection.SEC_194J_TECH,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("35000.00"),
            invoice_date=date(2025, 3, 15),
        )
        self.assertEqual(pre_apr_2025.threshold_applied_inr, Decimal("30000.00"))
        self.assertTrue(pre_apr_2025.tds_applicable)
        self.assertEqual(pre_apr_2025.tds_amount, Decimal("700.00"))

        post_apr_2025_below = _req(
            section=TDSSection.SEC_194J_TECH,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("35000.00"),
            invoice_date=date(2025, 4, 1),
        )
        self.assertEqual(post_apr_2025_below.threshold_applied_inr, Decimal("50000.00"))
        self.assertFalse(post_apr_2025_below.tds_applicable)

        pre_2020_tech = _req(
            section=TDSSection.SEC_194J_TECH,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("60000.00"),
            invoice_date=date(2019, 6, 15),
        )
        self.assertEqual(pre_2020_tech.tds_rate, Decimal("0.10"))
        self.assertEqual(pre_2020_tech.tds_amount, Decimal("6000.00"))

        no_pan = _req(
            section=TDSSection.SEC_194J_TECH,
            deductee_type=TDSDeducteeType.COMPANY,
            vendor_pan_available=False,
            invoice_taxable_inr=Decimal("60000.00"),
        )
        self.assertEqual(no_pan.tds_rate, Decimal("0.20"))
        self.assertEqual(no_pan.tds_amount, Decimal("12000.00"))
        self.assertTrue(any("instead of 2%" in w for w in no_pan.warnings))

    def test_sec_194i_plant_land_pre_and_post_finance_act_2025_and_206aa(self) -> None:
        plant_pre = _req(
            section=TDSSection.SEC_194I_PLANT,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("250000.00"),
            invoice_date=date(2025, 2, 15),
        )
        self.assertEqual(plant_pre.tds_rate, Decimal("0.02"))
        self.assertEqual(plant_pre.tds_amount, Decimal("5000.00"))
        self.assertEqual(plant_pre.threshold_applied_inr, Decimal("240000.00"))

        pre_catchup = _req(
            section=TDSSection.SEC_194I_PLANT,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("50000.00"),
            fy_cumulative_spend_inr=Decimal("200000.00"),
            invoice_date=date(2025, 2, 15),
        )
        self.assertEqual(pre_catchup.tds_amount, Decimal("1000.00"))
        self.assertEqual(pre_catchup.prior_spend_catchup_tds, Decimal("4000.00"))
        self.assertEqual(pre_catchup.total_tds_payable, Decimal("5000.00"))

        land_first = _req(
            section=TDSSection.SEC_194I_LAND,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("45000.00"),
            invoice_date=date(2026, 12, 10),
        )
        self.assertEqual(land_first.threshold_applied_inr, Decimal("50000.00"))
        self.assertEqual(land_first.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(land_first.tds_applicable)
        self.assertEqual(land_first.new_month_cumulative_spend_inr, Decimal("45000.00"))

        land_cross = _req(
            section=TDSSection.SEC_194I_LAND,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("15000.00"),
            month_cumulative_spend_inr=Decimal("45000.00"),
            invoice_date=date(2026, 12, 20),
        )
        self.assertEqual(land_cross.tds_rate, Decimal("0.10"))
        self.assertEqual(land_cross.tds_amount, Decimal("1500.00"))
        self.assertEqual(land_cross.prior_spend_catchup_tds, Decimal("4500.00"))
        self.assertEqual(land_cross.total_tds_payable, Decimal("6000.00"))
        self.assertTrue(any("Rs 50,000 Monthly Limit Crossed" in w for w in land_cross.warnings))

        plant_month_cross = _req(
            section=TDSSection.SEC_194I_PLANT,
            deductee_type=TDSDeducteeType.COMPANY,
            invoice_taxable_inr=Decimal("10000.00"),
            month_cumulative_spend_inr=Decimal("45000.00"),
            invoice_date=date(2026, 12, 20),
        )
        self.assertEqual(plant_month_cross.tds_rate, Decimal("0.02"))
        self.assertEqual(plant_month_cross.tds_amount, Decimal("200.00"))
        self.assertEqual(plant_month_cross.prior_spend_catchup_tds, Decimal("900.00"))
        self.assertEqual(plant_month_cross.total_tds_payable, Decimal("1100.00"))

        no_pan = _req(
            section=TDSSection.SEC_194I_LAND,
            deductee_type=TDSDeducteeType.COMPANY,
            vendor_pan_available=False,
            invoice_taxable_inr=Decimal("60000.00"),
        )
        self.assertEqual(no_pan.tds_rate, Decimal("0.20"))
        self.assertEqual(no_pan.tds_amount, Decimal("12000.00"))

    def test_sec_194q_exemption_excess_only_and_missing_pan_proviso(self) -> None:
        exempt = _req(
            section=TDSSection.SEC_194Q,
            prior_fy_turnover_inr=Decimal("100000000.00"),
            invoice_taxable_inr=Decimal("6000000.00"),
        )
        self.assertEqual(exempt.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(exempt.tds_applicable)
        self.assertEqual(
            exempt.tds_section,
            "Exempt u/s 194Q (Buyer prior-FY turnover <= Rs 10 Cr)",
        )

        crossing = _req(
            section=TDSSection.SEC_194Q,
            prior_fy_turnover_inr=Decimal("150000000.00"),
            invoice_taxable_inr=Decimal("1200000.00"),
            fy_cumulative_spend_inr=Decimal("4500000.00"),
        )
        self.assertTrue(crossing.tds_applicable)
        self.assertEqual(crossing.threshold_applied_inr, Decimal("5000000.00"))
        self.assertEqual(crossing.tds_rate, Decimal("0.001"))
        self.assertEqual(crossing.taxable_base_for_tds, Decimal("700000.00"))
        self.assertEqual(crossing.tds_amount, Decimal("700.00"))
        self.assertEqual(crossing.prior_spend_catchup_tds, ZERO)
        self.assertEqual(crossing.total_tds_payable, Decimal("700.00"))
        self.assertEqual(crossing.section_code, "194Q")
        self.assertEqual(crossing.challan_281_section_code, "94Q")

        subsequent = _req(
            section=TDSSection.SEC_194Q,
            prior_fy_turnover_inr=Decimal("150000000.00"),
            invoice_taxable_inr=Decimal("500000.00"),
            fy_cumulative_spend_inr=Decimal("5700000.00"),
            prior_tds_deducted_inr=Decimal("700.00"),
        )
        self.assertEqual(subsequent.taxable_base_for_tds, Decimal("500000.00"))
        self.assertEqual(subsequent.tds_amount, Decimal("500.00"))
        self.assertEqual(subsequent.prior_spend_catchup_tds, ZERO)
        self.assertEqual(subsequent.total_tds_payable, Decimal("500.00"))

        missing_pan = _req(
            section=TDSSection.SEC_194Q,
            prior_fy_turnover_inr=Decimal("150000000.00"),
            invoice_taxable_inr=Decimal("1200000.00"),
            fy_cumulative_spend_inr=Decimal("4500000.00"),
            vendor_pan_available=False,
        )
        self.assertEqual(missing_pan.tds_rate, Decimal("0.05"))
        self.assertEqual(missing_pan.taxable_base_for_tds, Decimal("700000.00"))
        self.assertEqual(missing_pan.tds_amount, Decimal("35000.00"))
        self.assertTrue(missing_pan.sec_206aa_applied)
        self.assertTrue(any("instead of 0.1%" in w for w in missing_pan.warnings))

        pre_inception = _req(
            section=TDSSection.SEC_194Q,
            prior_fy_turnover_inr=Decimal("150000000.00"),
            invoice_taxable_inr=Decimal("6000000.00"),
            invoice_date=date(2021, 6, 30),
        )
        self.assertEqual(pre_inception.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(pre_inception.tds_applicable)
        self.assertIn("2021-07-01", pre_inception.tds_section)

    def test_sec_195_foreign_saas_meta_ireland_and_treaty_rate(self) -> None:
        ireland = _req(
            vendor_kind=MetaTDSVendorKind.META_IRELAND,
            vendor_name="Meta Platforms Ireland Limited",
            invoice_taxable_inr=ZERO,
            usd_amount=Decimal("1200.00"),
            fx_rate=Decimal("85.00"),
        )
        self.assertEqual(ireland.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(ireland.sec_195_dtaa_review_required)
        self.assertFalse(ireland.tds_applicable)
        self.assertEqual(ireland.section_code, "195")
        self.assertEqual(ireland.challan_281_section_code, "195")
        self.assertEqual(ireland.tds_return_form, "27Q")
        self.assertTrue(ireland.rcm_applicable)
        self.assertEqual(ireland.rcm_igst_18, Decimal("18360.00"))
        self.assertEqual(ireland.gross_invoice_inr, Decimal("102000.00"))
        self.assertEqual(ireland.net_payable_to_vendor, Decimal("102000.00"))
        joined = " ".join(ireland.warnings)
        self.assertIn("Section 195", joined)
        self.assertIn("DTAA", joined)
        self.assertIn("TRC", joined)
        self.assertIn("Form 41 (earlier Form 10F)", joined)
        self.assertIn("No-PE", joined)
        self.assertIn("Form 145 (earlier Form 15CA)", joined)
        self.assertIn("Form 146 (earlier Form 15CB)", joined)
        self.assertIn("Form 144 (earlier Form 27Q)", joined)
        self.assertIn("Form 27Q", joined)
        self.assertIn("NOT yet on file", joined)

        saas = _req(
            vendor_kind=MetaTDSVendorKind.FOREIGN_SAAS,
            vendor_name="Shopify Inc",
            invoice_taxable_inr=ZERO,
            usd_amount=Decimal("100.00"),
            fx_rate=Decimal("85.00"),
        )
        self.assertEqual(saas.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(saas.sec_195_dtaa_review_required)
        self.assertEqual(saas.rcm_igst_18, Decimal("1530.00"))
        self.assertEqual(saas.section_code, "195")

        treaty = _req(
            section=TDSSection.SEC_195,
            vendor_name="Foreign SaaS Ltd",
            invoice_taxable_inr=Decimal("500000.00"),
            invoice_date=date(2027, 3, 20),
            sec_195_treaty_rate=Decimal("0.10"),
            dtaa_country="Ireland",
            has_trc_and_form10f=True,
        )
        self.assertEqual(treaty.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(treaty.sec_195_dtaa_review_required)
        self.assertTrue(treaty.tds_applicable)
        self.assertEqual(treaty.tds_rate, Decimal("0.10"))
        self.assertEqual(treaty.tds_amount, Decimal("50000.00"))
        self.assertEqual(treaty.total_tds_payable, Decimal("50000.00"))
        self.assertEqual(treaty.net_payable_to_vendor, Decimal("450000.00"))
        self.assertEqual(treaty.tds_deposit_due_date, date(2027, 4, 30))
        self.assertEqual(treaty.form_26q_due_date, date(2027, 5, 31))
        self.assertEqual(treaty.rcm_igst_18, Decimal("90000.00"))
        self.assertEqual(treaty.tds_return_form, "27Q")
        joined_treaty = " ".join(treaty.warnings)
        self.assertIn("DTAA country: Ireland", joined_treaty)
        self.assertNotIn("NOT yet on file", joined_treaty)
        self.assertIn("10% DTAA", treaty.tds_section)

        no_rcm = _req(
            section=TDSSection.SEC_195,
            invoice_taxable_inr=Decimal("100000.00"),
            apply_gst_rcm=False,
        )
        self.assertFalse(no_rcm.rcm_applicable)
        self.assertEqual(no_rcm.rcm_igst_18, ZERO)
        self.assertEqual(no_rcm.safe_end_state, SafeEndState.NEEDS_REVIEW)

        zero_195 = _req(section=TDSSection.SEC_195, invoice_taxable_inr=ZERO)
        self.assertEqual(zero_195.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)


class TestA6SQLitePersistence(unittest.TestCase):
    def test_migration_v5_to_v6_creates_tables_and_snapshot(self) -> None:
        self.assertGreaterEqual(LATEST_SCHEMA_VERSION, 6)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "mig_v6.db"
            store = WorkspaceStore(db)
            self.assertEqual(store.schema_version, LATEST_SCHEMA_VERSION)
            conn = sqlite3.connect(str(db))
            try:
                conn.execute("DROP TABLE tds_register_entries")
                conn.execute("DROP TABLE tds_vendor_fy_totals")
                conn.execute("DELETE FROM schema_migrations WHERE version = 6")
                conn.execute("PRAGMA user_version = 5")
                conn.commit()
            finally:
                conn.close()
            self.assertEqual(get_schema_version(db), 5)
            upgraded = WorkspaceStore(db)
            self.assertEqual(upgraded.schema_version, LATEST_SCHEMA_VERSION)
            self.assertEqual(get_schema_version(db), LATEST_SCHEMA_VERSION)
            self.assertIsNotNone(upgraded.last_migration_snapshot)
            self.assertEqual(upgraded.list_tds_entries(), [])
            self.assertEqual(upgraded.list_tds_vendor_fy_totals(), [])
            conn = sqlite3.connect(str(db))
            try:
                tables = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                versions = {
                    int(r[0])
                    for r in conn.execute(
                        "SELECT version FROM schema_migrations"
                    ).fetchall()
                }
            finally:
                conn.close()
            self.assertIn("tds_register_entries", tables)
            self.assertIn("tds_vendor_fy_totals", tables)
            self.assertIn(6, versions)

    def test_fy_catchup_auto_tracked_company_isolation_duplicate_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "tds_store.db")
            # Four 194C company bills: 25k + 25k + 28k + 27k -> crossing bill catches Rs 1,560.
            amounts = [
                (Decimal("25000.00"), "INV-1"),
                (Decimal("25000.00"), "INV-2"),
                (Decimal("28000.00"), "INV-3"),
                (Decimal("27000.00"), "INV-4"),
            ]
            records = []
            results = []
            for idx, (amt, inv_no) in enumerate(amounts):
                rec, res = store.record_tds_entry(
                    _reg(
                        vendor_name="Packaging Co",
                        vendor_pan="AABCP1234C",
                        invoice_no=inv_no,
                        invoice_taxable_inr=amt,
                        invoice_date=date(2026, 4 + idx, 5),
                    )
                )
                records.append(rec)
                results.append(res)
            self.assertEqual([r.tds_amount for r in results[:3]], [ZERO, ZERO, ZERO])
            self.assertEqual(results[3].tds_amount, Decimal("540.00"))
            self.assertEqual(results[3].prior_spend_catchup_tds, Decimal("1560.00"))
            self.assertEqual(results[3].total_tds_payable, Decimal("2100.00"))
            self.assertEqual(records[3].total_tds_payable_inr, Decimal("2100.00"))

            total = store.get_tds_vendor_fy_total(
                vendor_name="Packaging Co",
                vendor_pan="AABCP1234C",
                section=TDSSection.SEC_194C,
                financial_year="2026-27",
            )
            self.assertIsNotNone(total)
            assert total is not None
            self.assertEqual(total.cumulative_taxable_inr, Decimal("105000.00"))
            self.assertEqual(total.cumulative_tds_deducted_inr, Decimal("2100.00"))
            self.assertEqual(total.entry_count, 4)
            self.assertEqual(total.last_invoice_date, "2026-07-05")

            # Duplicate vendor invoice for same FY + section is rejected.
            with self.assertRaises(ValueError) as dup_ctx:
                store.record_tds_entry(
                    _reg(
                        vendor_name="Packaging Co",
                        vendor_pan="AABCP1234C",
                        invoice_no="  inv-4  ",
                        invoice_taxable_inr=Decimal("10000.00"),
                        invoice_date=date(2026, 7, 6),
                    )
                )
            self.assertIn("Duplicate TDS register entry", str(dup_ctx.exception))

            # Company isolation: Company B same vendor PAN starts from zero.
            store.create_company(
                CompanyCreateRequest(
                    company_id="co-b",
                    brand_name="Second Brand Pvt Ltd",
                    entity_type=EntityType.PRIVATE_LIMITED,
                    prior_fy_turnover_inr=Decimal("20000000.00"),
                )
            )
            rec_b, res_b = store.record_tds_entry(
                _reg(
                    company_id="co-b",
                    vendor_name="Packaging Co",
                    vendor_pan="AABCP1234C",
                    invoice_no="INV-4",
                    invoice_taxable_inr=Decimal("27000.00"),
                    invoice_date=date(2026, 7, 5),
                )
            )
            self.assertFalse(res_b.tds_applicable)
            self.assertEqual(rec_b.tds_amount_inr, ZERO)
            total_b = store.get_tds_vendor_fy_total(
                vendor_name="Packaging Co",
                vendor_pan="AABCP1234C",
                section=TDSSection.SEC_194C,
                financial_year="2026-27",
                company_id="co-b",
            )
            self.assertIsNotNone(total_b)
            assert total_b is not None
            self.assertEqual(total_b.cumulative_taxable_inr, Decimal("27000.00"))
            self.assertEqual(total_b.cumulative_tds_deducted_inr, ZERO)
            self.assertEqual(total_b.entry_count, 1)
            total_a = store.get_tds_vendor_fy_total(
                vendor_name="Packaging Co",
                vendor_pan="AABCP1234C",
                section=TDSSection.SEC_194C,
                financial_year="2026-27",
            )
            assert total_a is not None
            self.assertEqual(total_a.cumulative_taxable_inr, Decimal("105000.00"))
            self.assertEqual(total_a.entry_count, 4)

            # Delete the crossing entry and verify recomputed exact Decimal totals.
            self.assertTrue(store.delete_tds_entry(records[3].entry_id))
            self.assertFalse(store.delete_tds_entry("tds-missing"))
            after_delete = store.get_tds_vendor_fy_total(
                vendor_name="Packaging Co",
                vendor_pan="AABCP1234C",
                section=TDSSection.SEC_194C,
                financial_year="2026-27",
            )
            assert after_delete is not None
            self.assertEqual(after_delete.cumulative_taxable_inr, Decimal("78000.00"))
            self.assertEqual(after_delete.cumulative_tds_deducted_inr, ZERO)
            self.assertEqual(after_delete.entry_count, 3)
            self.assertEqual(after_delete.last_invoice_date, "2026-06-05")

            # Reset workspace clears TDS tables for that company only.
            store.reset_workspace()
            self.assertEqual(store.list_tds_entries(), [])
            self.assertEqual(store.list_tds_vendor_fy_totals(), [])
            b_entries = store.list_tds_entries(company_id="co-b")
            self.assertEqual(len(b_entries), 1)

    def test_194j_separate_buckets_and_194i_combined_rent_in_sqlite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "tds_buckets.db")
            tech_rec, tech_res = store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194J_TECH,
                    vendor_name="Tech Consultant LLP",
                    vendor_pan="AABCT1234C",
                    invoice_no="T-1",
                    invoice_taxable_inr=Decimal("45000.00"),
                )
            )
            prof_rec, prof_res = store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194J_PROF,
                    vendor_name="Tech Consultant LLP",
                    vendor_pan="AABCT1234C",
                    invoice_no="P-1",
                    invoice_taxable_inr=Decimal("45000.00"),
                )
            )
            # Each bucket sees only its own Rs 45k (both <= Rs 50k threshold).
            self.assertFalse(tech_res.tds_applicable)
            self.assertFalse(prof_res.tds_applicable)
            self.assertEqual(tech_rec.threshold_bucket, "194J_TECH")
            self.assertEqual(prof_rec.threshold_bucket, "194J_PROF")
            tech_total = store.get_tds_vendor_fy_total(
                vendor_name="Tech Consultant LLP",
                vendor_pan="AABCT1234C",
                section=TDSSection.SEC_194J_TECH,
                financial_year="2026-27",
            )
            prof_total = store.get_tds_vendor_fy_total(
                vendor_name="Tech Consultant LLP",
                vendor_pan="AABCT1234C",
                section=TDSSection.SEC_194J_PROF,
                financial_year="2026-27",
            )
            assert tech_total is not None and prof_total is not None
            self.assertEqual(tech_total.cumulative_taxable_inr, Decimal("45000.00"))
            self.assertEqual(prof_total.cumulative_taxable_inr, Decimal("45000.00"))
            # Second TECH bill crosses the Rs 50k FY bucket; PROF bucket is untouched.
            _, tech2 = store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194J_TECH,
                    vendor_name="Tech Consultant LLP",
                    vendor_pan="AABCT1234C",
                    invoice_no="T-2",
                    invoice_taxable_inr=Decimal("10000.00"),
                    invoice_date=date(2026, 12, 15),
                )
            )
            self.assertTrue(tech2.tds_applicable)
            self.assertEqual(tech2.tds_amount, Decimal("200.00"))
            self.assertEqual(tech2.prior_spend_catchup_tds, Decimal("900.00"))
            self.assertEqual(tech2.total_tds_payable, Decimal("1100.00"))

            # Combined 194I monthly bucket: PLANT 2% first then LAND 10%.
            _, plant_res = store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194I_PLANT,
                    vendor_name="Sharma Properties",
                    vendor_pan="AABCS1234C",
                    invoice_no="R-1",
                    invoice_taxable_inr=Decimal("30000.00"),
                    invoice_date=date(2026, 12, 5),
                )
            )
            self.assertFalse(plant_res.tds_applicable)
            _, land_res = store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194I_LAND,
                    vendor_name="Sharma Properties",
                    vendor_pan="AABCS1234C",
                    invoice_no="R-2",
                    invoice_taxable_inr=Decimal("30000.00"),
                    invoice_date=date(2026, 12, 10),
                )
            )
            # Combined month = Rs 60,000 > Rs 50,000; LAND 10% on 30k + catch-up on PLANT 30k @ 2%.
            self.assertTrue(land_res.tds_applicable)
            self.assertEqual(land_res.tds_rate, Decimal("0.10"))
            self.assertEqual(land_res.tds_amount, Decimal("3000.00"))
            self.assertEqual(land_res.prior_spend_catchup_tds, Decimal("600.00"))
            self.assertEqual(land_res.total_tds_payable, Decimal("3600.00"))
            rent_total = store.get_tds_vendor_fy_total(
                vendor_name="Sharma Properties",
                vendor_pan="AABCS1234C",
                section=TDSSection.SEC_194I_LAND,
                financial_year="2026-27",
            )
            assert rent_total is not None
            self.assertEqual(rent_total.cumulative_taxable_inr, Decimal("60000.00"))
            self.assertEqual(rent_total.cumulative_tds_deducted_inr, Decimal("3600.00"))
            self.assertEqual(rent_total.entry_count, 2)

            # Reverse order: LAND 30k first, then PLANT 30k second.
            _, land_first = store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194I_LAND,
                    vendor_name="Verma Estates",
                    vendor_pan="AABCV1234C",
                    invoice_no="V-1",
                    invoice_taxable_inr=Decimal("30000.00"),
                    invoice_date=date(2026, 12, 5),
                )
            )
            self.assertFalse(land_first.tds_applicable)
            _, plant_second = store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194I_PLANT,
                    vendor_name="Verma Estates",
                    vendor_pan="AABCV1234C",
                    invoice_no="V-2",
                    invoice_taxable_inr=Decimal("30000.00"),
                    invoice_date=date(2026, 12, 10),
                )
            )
            self.assertTrue(plant_second.tds_applicable)
            self.assertEqual(plant_second.tds_rate, Decimal("0.02"))
            self.assertEqual(plant_second.tds_amount, Decimal("600.00"))
            self.assertEqual(plant_second.prior_spend_catchup_tds, Decimal("3000.00"))
            self.assertEqual(plant_second.total_tds_payable, Decimal("3600.00"))
            verma_total = store.get_tds_vendor_fy_total(
                vendor_name="Verma Estates",
                vendor_pan="AABCV1234C",
                section=TDSSection.SEC_194I_PLANT,
                financial_year="2026-27",
            )
            assert verma_total is not None
            self.assertEqual(verma_total.cumulative_taxable_inr, Decimal("60000.00"))
            self.assertEqual(verma_total.cumulative_tds_deducted_inr, Decimal("3600.00"))
            self.assertEqual(verma_total.entry_count, 2)

    def test_sec_195_usd_inr_base_persistence_and_blank_deduction_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "tds_usd195.db")
            rec195, res195 = store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_195,
                    vendor_name="Global SaaS Inc",
                    vendor_pan="",
                    deductee_type=TDSDeducteeType.FOREIGN_NON_RESIDENT,
                    invoice_no="USD-195",
                    invoice_date=date(2027, 3, 10),
                    invoice_taxable_inr=ZERO,
                    usd_amount=Decimal("1200.00"),
                    fx_rate=Decimal("85.00"),
                    sec_195_treaty_rate=Decimal("0.10"),
                    dtaa_country="Ireland",
                    has_trc_and_form10f=True,
                )
            )
            self.assertEqual(res195.gross_invoice_inr, Decimal("102000.00"))
            self.assertEqual(res195.total_tds_payable, Decimal("10200.00"))
            self.assertEqual(rec195.invoice_taxable_inr, Decimal("102000.00"))
            self.assertEqual(rec195.gross_invoice_inr, Decimal("102000.00"))

            rec_below, res_below = store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194H,
                    vendor_name="Small Shop",
                    vendor_pan="AABCS9012A",
                    deductee_type=TDSDeducteeType.COMPANY,
                    invoice_no="SMALL-1",
                    invoice_date=date(2026, 12, 18),
                    invoice_taxable_inr=Decimal("10000.00"),
                )
            )
            self.assertFalse(res_below.tds_applicable)
            self.assertFalse(rec_below.tds_applicable)

            entries = store.list_tds_entries(financial_year="2026-27")
            totals = store.list_tds_vendor_fy_totals(financial_year="2026-27")
            export = build_tds_register_export("default", "2026-27", entries, totals)
            row195 = [r for r in export.challan_281_rows if r.section_code == "195"]
            self.assertEqual(len(row195), 1)
            self.assertEqual(row195[0].total_taxable_value_inr, Decimal("102000.00"))
            self.assertEqual(row195[0].total_tds_payable_inr, Decimal("10200.00"))
            self.assertEqual(export.total_taxable_inr, Decimal("112000.00"))

            parsed = list(csv.DictReader(io.StringIO(export.form_26q_csv)))
            below_rows = [r for r in parsed if r["reason_code"] == "BELOW_THRESHOLD"]
            self.assertEqual(len(below_rows), 1)
            self.assertEqual(below_rows[0]["date_of_deduction"], "")
            self.assertEqual(below_rows[0]["date_of_payment_or_credit"], "2026-12-18")

    def test_lowercase_pan_normalization_and_missing_pan_gstin_no_leak(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "tds_pan.db")
            rec_lower, res_lower = store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194C,
                    vendor_name="Lower Pan Vendor",
                    vendor_pan="aabcp1234c",
                    invoice_no="LOWER-1",
                    invoice_taxable_inr=Decimal("50000.00"),
                )
            )
            self.assertTrue(res_lower.tds_applicable)
            self.assertEqual(rec_lower.vendor_pan, "AABCP1234C")
            self.assertEqual(rec_lower.vendor_key, "PAN:AABCP1234C")
            self.assertEqual(rec_lower.tds_amount_inr, Decimal("1000.00"))

            rec_nop, res_nop = store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194C,
                    vendor_name="GSTIN Only Vendor",
                    vendor_pan="",
                    vendor_gstin="27AABCP1234C1Z4",
                    vendor_pan_available=False,
                    invoice_no="NOPAN-1",
                    invoice_taxable_inr=Decimal("50000.00"),
                )
            )
            self.assertEqual(rec_nop.vendor_pan, "")
            self.assertEqual(rec_nop.vendor_key, "NAME:GSTIN_ONLY_VENDOR")
            self.assertTrue(rec_nop.sec_206aa_applied)
            self.assertTrue(res_nop.sec_206aa_applied)
            self.assertEqual(rec_nop.tds_rate, Decimal("0.20"))
            self.assertEqual(rec_nop.tds_amount_inr, Decimal("10000.00"))

            totals = store.list_tds_vendor_fy_totals(financial_year="2026-27")
            self.assertEqual(
                {t.vendor_key for t in totals},
                {"PAN:AABCP1234C", "NAME:GSTIN_ONLY_VENDOR"},
            )

    def test_mixed_194c_single_and_aggregate_catchup_sequence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "tds_mixed_194c.db")
            seq = [
                (Decimal("25000.00"), "MIX-1", date(2026, 4, 5)),
                (Decimal("40000.00"), "MIX-2", date(2026, 5, 5)),
                (Decimal("40000.00"), "MIX-3", date(2026, 6, 5)),
            ]
            results = []
            for amt, inv_no, inv_date in seq:
                _, res = store.record_tds_entry(
                    _reg(
                        section=TDSSection.SEC_194C,
                        vendor_name="Packaging Co",
                        vendor_pan="AABCP1234C",
                        invoice_no=inv_no,
                        invoice_taxable_inr=amt,
                        invoice_date=inv_date,
                    )
                )
                results.append(res)
            self.assertEqual(results[0].tds_amount, ZERO)
            self.assertEqual(results[0].total_tds_payable, ZERO)
            self.assertEqual(results[1].tds_amount, Decimal("800.00"))
            self.assertEqual(results[1].prior_spend_catchup_tds, ZERO)
            self.assertEqual(results[1].total_tds_payable, Decimal("800.00"))
            self.assertEqual(results[2].tds_amount, Decimal("800.00"))
            self.assertEqual(results[2].prior_spend_catchup_tds, Decimal("500.00"))
            self.assertEqual(results[2].total_tds_payable, Decimal("1300.00"))
            self.assertEqual(
                results[1].total_tds_payable + results[2].total_tds_payable,
                Decimal("2100.00"),
            )
            total = store.get_tds_vendor_fy_total(
                vendor_name="Packaging Co",
                vendor_pan="AABCP1234C",
                section=TDSSection.SEC_194C,
                financial_year="2026-27",
            )
            assert total is not None
            self.assertEqual(total.cumulative_taxable_inr, Decimal("105000.00"))
            self.assertEqual(total.cumulative_tds_deducted_inr, Decimal("2100.00"))
            self.assertEqual(total.entry_count, 3)

    def test_delete_tds_entry_restores_latest_remaining_vendor_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "tds_delete_meta.db")
            store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194C,
                    vendor_name="Old Vendor Name",
                    vendor_pan="AABCP1234C",
                    invoice_no="META-1",
                    invoice_taxable_inr=Decimal("25000.00"),
                    invoice_date=date(2026, 4, 5),
                )
            )
            rec2, _ = store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194C,
                    vendor_name="New Vendor Name",
                    vendor_pan="AABCP1234C",
                    invoice_no="META-2",
                    invoice_taxable_inr=Decimal("25000.00"),
                    invoice_date=date(2026, 5, 5),
                )
            )
            before = store.get_tds_vendor_fy_total(
                vendor_name="Old Vendor Name",
                vendor_pan="AABCP1234C",
                section=TDSSection.SEC_194C,
                financial_year="2026-27",
            )
            assert before is not None
            self.assertEqual(before.vendor_name, "New Vendor Name")
            self.assertTrue(store.delete_tds_entry(rec2.entry_id))
            after = store.get_tds_vendor_fy_total(
                vendor_name="Old Vendor Name",
                vendor_pan="AABCP1234C",
                section=TDSSection.SEC_194C,
                financial_year="2026-27",
            )
            assert after is not None
            self.assertEqual(after.vendor_name, "Old Vendor Name")
            self.assertEqual(after.vendor_pan, "AABCP1234C")
            self.assertEqual(after.entry_count, 1)
            self.assertEqual(after.cumulative_taxable_inr, Decimal("25000.00"))

    def test_backup_restore_preserves_tds_register_and_vendor_totals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "tds_backup.db")
            store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194C,
                    vendor_name="Backup Vendor",
                    vendor_pan="AABCB1234C",
                    invoice_no="BK-1",
                    invoice_taxable_inr=Decimal("50000.00"),
                    invoice_date=date(2027, 3, 20),
                )
            )
            zip_bytes, meta = store.create_backup_zip()
            self.assertEqual(meta["counts"]["tds_register_entries"], 1)
            self.assertEqual(meta["counts"]["tds_vendor_fy_totals"], 1)
            store.reset_workspace()
            self.assertEqual(store.list_tds_entries(), [])
            store.restore_from_backup_zip(zip_bytes)
            entries = store.list_tds_entries(financial_year="2026-27")
            totals = store.list_tds_vendor_fy_totals(financial_year="2026-27")
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0].vendor_name, "Backup Vendor")
            self.assertEqual(entries[0].total_tds_payable_inr, Decimal("1000.00"))
            self.assertEqual(entries[0].tds_deposit_due_date, date(2027, 4, 30))
            self.assertEqual(len(totals), 1)
            self.assertEqual(totals[0].cumulative_tds_deducted_inr, Decimal("1000.00"))


class TestA6ExportsAndInjectionDefense(unittest.TestCase):
    def test_challan_281_form_26q_form_27q_grouping_and_csv_injection_safety(self) -> None:
        self.assertEqual(
            _sanitize_csv_cell('=HYPERLINK("http://evil.com","click")'),
            '\'=HYPERLINK("http://evil.com","click")',
        )
        self.assertEqual(_sanitize_csv_cell("Acme\n=CMD|'/C calc'!A0"), "Acme =CMD|'/C calc'!A0")
        self.assertEqual(_sanitize_csv_cell("  +1+1"), "'  +1+1")

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "tds_export.db")
            store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194C,
                    vendor_name="Acme Packaging Pvt Ltd",
                    vendor_pan="AABCP1234C",
                    invoice_no="ACME-1",
                    invoice_taxable_inr=Decimal("50000.00"),
                    invoice_date=date(2027, 3, 20),
                )
            )
            store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194C,
                    vendor_name="Ravi Contractor",
                    vendor_pan="AABCR5678D",
                    deductee_type=TDSDeducteeType.INDIVIDUAL_HUF,
                    invoice_no="RAVI-1",
                    invoice_taxable_inr=Decimal("50000.00"),
                    invoice_date=date(2026, 12, 15),
                )
            )
            store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_195,
                    vendor_name="Foreign SaaS Ltd",
                    vendor_pan="",
                    deductee_type=TDSDeducteeType.FOREIGN_NON_RESIDENT,
                    invoice_no="FS-1",
                    invoice_taxable_inr=Decimal("100000.00"),
                    invoice_date=date(2027, 3, 10),
                    sec_195_treaty_rate=Decimal("0.10"),
                    dtaa_country="Ireland",
                    has_trc_and_form10f=True,
                )
            )
            store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194H,
                    vendor_name='=HYPERLINK("http://evil.com","click")',
                    vendor_pan="AABCE1234F",
                    invoice_no="HYPER-1",
                    invoice_taxable_inr=Decimal("50000.00"),
                    invoice_date=date(2026, 12, 16),
                )
            )
            store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194C,
                    vendor_name="Acme\n=CMD|'/C calc'!A0",
                    vendor_pan="",
                    vendor_pan_available=False,
                    invoice_no="MULTI-1",
                    invoice_taxable_inr=Decimal("50000.00"),
                    invoice_date=date(2026, 12, 17),
                )
            )
            store.record_tds_entry(
                _reg(
                    section=TDSSection.SEC_194H,
                    vendor_name="Small Shop",
                    vendor_pan="AABCS9012A",
                    invoice_no="SMALL-1",
                    invoice_taxable_inr=Decimal("10000.00"),
                    invoice_date=date(2026, 12, 18),
                )
            )

            entries = store.list_tds_entries(financial_year="2026-27")
            totals = store.list_tds_vendor_fy_totals(financial_year="2026-27")
            self.assertEqual(len(entries), 6)
            result = build_tds_register_export("default", "2026-27", entries, totals)

            self.assertEqual(result.entry_count, 6)
            self.assertEqual(result.form_26q_entry_count, 5)
            self.assertEqual(result.sec_195_review_count, 1)
            self.assertEqual(result.sec_206aa_count, 1)
            self.assertEqual(result.total_taxable_inr, Decimal("310000.00"))
            self.assertEqual(result.total_regular_tds_inr, Decimal("22500.00"))
            self.assertEqual(result.total_catchup_tds_inr, ZERO)
            self.assertEqual(result.total_tds_payable_inr, Decimal("22500.00"))
            self.assertEqual(result.total_sec_195_remittance_inr, Decimal("100000.00"))
            self.assertEqual(result.safe_end_state, SafeEndState.NEEDS_REVIEW)
            self.assertEqual(len(result.challan_281_rows), 5)

            rows = result.challan_281_rows
            march_194c = [
                r
                for r in rows
                if r.section_code == "194C"
                and r.major_head_code == "0020"
                and r.return_period == "032027"
            ]
            self.assertEqual(len(march_194c), 1)
            self.assertEqual(march_194c[0].assessment_year, "2027-28")
            self.assertEqual(march_194c[0].deduction_month, "2027-03")
            self.assertEqual(march_194c[0].deposit_due_date, date(2027, 4, 30))
            self.assertEqual(march_194c[0].total_tds_payable_inr, Decimal("1000.00"))
            self.assertEqual(march_194c[0].nature_of_payment_code, "94C")

            row_195 = [r for r in rows if r.section_code == "195"]
            self.assertEqual(len(row_195), 1)
            self.assertEqual(row_195[0].tds_return_form, "27Q")
            self.assertEqual(row_195[0].nature_of_payment_code, "195")
            self.assertEqual(row_195[0].sec_195_review_count, 1)
            self.assertEqual(row_195[0].total_tds_payable_inr, Decimal("10000.00"))
            self.assertEqual(row_195[0].deposit_due_date, date(2027, 4, 30))

            row_206aa = [
                r
                for r in rows
                if r.section_code == "194C"
                and r.major_head_code == "0020"
                and r.return_period == "122026"
            ]
            self.assertEqual(len(row_206aa), 1)
            self.assertEqual(row_206aa[0].sec_206aa_entries_count, 1)
            self.assertEqual(row_206aa[0].total_tds_payable_inr, Decimal("10000.00"))

            row_ind = [r for r in rows if r.section_code == "194C" and r.major_head_code == "0021"]
            self.assertEqual(len(row_ind), 1)
            self.assertEqual(row_ind[0].total_tds_payable_inr, Decimal("500.00"))

            challan_csv = result.challan_281_csv
            self.assertTrue(challan_csv.startswith("financial_year,assessment_year,deduction_month"))
            self.assertIn("2027-04-30", challan_csv)
            self.assertIn("0021", challan_csv)
            self.assertIn("0020", challan_csv)
            self.assertFalse(any(line.startswith(("=", "+", "-", "@")) for line in challan_csv.splitlines()))

            f26q = result.form_26q_csv
            self.assertTrue(f26q.startswith("financial_year,quarter,form_26q_due_date"))
            self.assertEqual(f26q.count("\n"), 6)  # header + 5 domestic rows
            self.assertIn("'=HYPERLINK", f26q)
            self.assertIn("Acme =CMD|'/C calc'!A0", f26q)
            self.assertNotIn("\n=CMD", f26q)
            self.assertFalse(any(line.startswith(("=", "+", "-", "@")) for line in f26q.splitlines()))
            self.assertIn("PANNOTAVBL", f26q)
            self.assertIn("BELOW_THRESHOLD", f26q)
            self.assertNotIn("Foreign SaaS Ltd", f26q)

            f27q = result.form_27q_review_csv
            self.assertIn("form_15ca_15cb_note", f27q)
            self.assertIn("Foreign SaaS Ltd", f27q)
            self.assertIn("18000.00", f27q)
            self.assertIn("true", f27q)
            self.assertNotIn("Acme Packaging Pvt Ltd", f27q)

            # Direct builders remain deterministic and sanitized.
            rows_again = build_challan_281_rows(entries)
            self.assertEqual(export_challan_281_csv(rows_again), result.challan_281_csv)
            self.assertEqual(export_form_26q_working_csv(entries), f26q)
            self.assertEqual(export_form_27q_review_csv(entries), f27q)

            parsed_26q = list(csv.DictReader(io.StringIO(f26q)))
            below = [r for r in parsed_26q if r["reason_code"] == "BELOW_THRESHOLD"]
            self.assertEqual(len(below), 1)
            self.assertEqual(below[0]["date_of_deduction"], "")
            applicable = [r for r in parsed_26q if r["reason_code"] == ""]
            self.assertTrue(applicable)
            self.assertTrue(all(r["date_of_deduction"] for r in applicable))

    def test_form_26q_subclause_section_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "tds_labels.db")
            entries_spec = [
                (TDSSection.SEC_194J_TECH, "Tech Co", "AABCT1234C", "L-1", "60000.00"),
                (TDSSection.SEC_194J_PROF, "Prof Co", "AABCP5678D", "L-2", "60000.00"),
                (TDSSection.SEC_194J_DIRECTOR, "Dir Co", "AABCD9012E", "L-3", "5000.00"),
                (TDSSection.SEC_194I_PLANT, "Plant Co", "AABCP3456F", "L-4", "60000.00"),
                (TDSSection.SEC_194I_LAND, "Land Co", "AABCL7890G", "L-5", "60000.00"),
            ]
            for section, vendor, pan, inv_no, amt in entries_spec:
                store.record_tds_entry(
                    _reg(
                        section=section,
                        vendor_name=vendor,
                        vendor_pan=pan,
                        invoice_no=inv_no,
                        invoice_taxable_inr=Decimal(amt),
                        invoice_date=date(2026, 12, 14),
                    )
                )
            csv_text = export_form_26q_working_csv(
                store.list_tds_entries(financial_year="2026-27")
            )
            parsed = list(csv.DictReader(io.StringIO(csv_text)))
            labels = {r["deductee_name"]: r["section_label"] for r in parsed}
            self.assertEqual(labels["Tech Co"], "194J(a) Technical")
            self.assertEqual(labels["Prof Co"], "194J(b) Professional")
            self.assertEqual(labels["Dir Co"], "194J(ba) Director")
            self.assertEqual(labels["Plant Co"], "194I(a) Plant & Machinery")
            self.assertEqual(labels["Land Co"], "194I(b) Land & Building")


class TestA6FastAPIEndpoints(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "tds_api.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token_resp = self.client.get("/api/v1/security/csrf")
        self.assertEqual(token_resp.status_code, 200)
        self.headers = {"X-Lemon-CSRF": token_resp.json()["csrf_token"]}

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def test_tds_calculate_register_exports_and_delete_e2e(self) -> None:
        # 1. POST /api/v1/tds/calculate (below threshold -> 200; applicable -> 422 review_draft)
        r_calc_ok = self.client.post(
            "/api/v1/tds/calculate",
            json={
                "entity_type": "private_limited",
                "section": "194H",
                "deductee_type": "company",
                "invoice_taxable_inr": "10000.00",
                "invoice_date": "2026-12-14",
            },
        )
        self.assertEqual(r_calc_ok.status_code, 200, r_calc_ok.text)
        self.assertEqual(r_calc_ok.json()["tds_amount"], "0.00")

        r_calc_review = self.client.post(
            "/api/v1/tds/calculate",
            headers=self.headers,
            json={
                "entity_type": "private_limited",
                "section": "194O",
                "deductee_type": "company",
                "invoice_taxable_inr": "200000.00",
                "invoice_date": "2024-10-01",
            },
        )
        self.assertEqual(r_calc_review.status_code, 422, r_calc_review.text)
        review_body = r_calc_review.json()
        self.assertEqual(review_body["status"], "review_draft")
        self.assertEqual(review_body["result"]["tds_amount"], "200.00")

        # 2. POST register entries: applicable -> 422 (persisted review_draft) with entry + calculation
        r_create = self.client.post(
            "/api/v1/tds/register/entries",
            headers=self.headers,
            json={
                "section": "194C",
                "vendor_name": "Acme Packaging Pvt Ltd",
                "vendor_pan": "AABCP1234C",
                "deductee_type": "company",
                "invoice_no": "API-1",
                "invoice_date": "2026-12-14",
                "invoice_taxable_inr": "50000.00",
            },
        )
        self.assertEqual(r_create.status_code, 422, r_create.text)
        create_body = r_create.json()
        self.assertEqual(create_body["status"], "review_draft")
        self.assertEqual(create_body["safe_end_state"], "needs_review")
        self.assertEqual(create_body["entry"]["invoice_no"], "API-1")
        self.assertEqual(create_body["calculation"]["tds_amount"], "1000.00")
        entry_id = create_body["entry"]["entry_id"]

        # Below-threshold entry returns 200 with entry + calculation
        r_create_auto = self.client.post(
            "/api/v1/tds/register/entries",
            headers=self.headers,
            json={
                "section": "194H",
                "vendor_name": "Small Shop",
                "vendor_pan": "AABCS9012A",
                "deductee_type": "company",
                "invoice_no": "API-SMALL",
                "invoice_date": "2026-12-15",
                "invoice_taxable_inr": "10000.00",
            },
        )
        self.assertEqual(r_create_auto.status_code, 200, r_create_auto.text)
        auto_body = r_create_auto.json()
        self.assertEqual(auto_body["safe_end_state"], "auto_verified")
        self.assertEqual(auto_body["entry"]["tds_amount_inr"], "0.00")
        self.assertEqual(auto_body["calculation"]["tds_applicable"], False)

        # Sec 195 entry persists as needs_review and Form 27Q review
        r_195 = self.client.post(
            "/api/v1/tds/register/entries",
            headers=self.headers,
            json={
                "section": "195",
                "vendor_name": "Foreign SaaS Ltd",
                "deductee_type": "foreign_non_resident",
                "invoice_no": "API-195",
                "invoice_date": "2027-03-10",
                "invoice_taxable_inr": "100000.00",
                "sec_195_treaty_rate": "0.10",
                "dtaa_country": "Ireland",
                "has_trc_and_form10f": True,
            },
        )
        self.assertEqual(r_195.status_code, 422, r_195.text)
        self.assertTrue(r_195.json()["calculation"]["sec_195_dtaa_review_required"])
        self.assertEqual(r_195.json()["calculation"]["tds_return_form"], "27Q")

        # Duplicate invoice -> 422 clean error
        r_dup = self.client.post(
            "/api/v1/tds/register/entries",
            headers=self.headers,
            json={
                "section": "194C",
                "vendor_name": "Acme Packaging Pvt Ltd",
                "vendor_pan": "AABCP1234C",
                "deductee_type": "company",
                "invoice_no": "  api-1 ",
                "invoice_date": "2026-12-15",
                "invoice_taxable_inr": "10000.00",
            },
        )
        self.assertEqual(r_dup.status_code, 422)
        self.assertIn("Duplicate TDS register entry", r_dup.json()["error"])

        # Invalid PAN -> 422 clean error
        r_bad_pan = self.client.post(
            "/api/v1/tds/register/entries",
            headers=self.headers,
            json={
                "section": "194C",
                "vendor_name": "Bad Pan Vendor",
                "vendor_pan": "BAD",
                "deductee_type": "company",
                "invoice_no": "API-BAD",
                "invoice_date": "2026-12-15",
                "invoice_taxable_inr": "50000.00",
            },
        )
        self.assertEqual(r_bad_pan.status_code, 422)
        self.assertIn("Invalid 10-character PAN format", r_bad_pan.json()["error"])

        # 3. GET entries
        r_entries = self.client.get(
            "/api/v1/tds/register/entries", params={"financial_year": "2026-27"}
        )
        self.assertEqual(r_entries.status_code, 200)
        self.assertEqual(r_entries.json()["count"], 3)
        r_194c = self.client.get(
            "/api/v1/tds/register/entries", params={"section_code": "194C"}
        )
        self.assertEqual(r_194c.status_code, 200)
        self.assertEqual(r_194c.json()["count"], 1)

        # 4. GET vendor totals
        r_totals = self.client.get(
            "/api/v1/tds/register/vendor-totals", params={"financial_year": "2026-27"}
        )
        self.assertEqual(r_totals.status_code, 200)
        totals_body = r_totals.json()
        self.assertEqual(totals_body["count"], 3)
        acme_totals = [
            t for t in totals_body["vendor_totals"] if t["vendor_name"] == "Acme Packaging Pvt Ltd"
        ]
        self.assertEqual(len(acme_totals), 1)
        self.assertEqual(acme_totals[0]["cumulative_tds_deducted_inr"], "1000.00")

        # 5. GET challan-281 csv + json
        r_challan_csv = self.client.get(
            "/api/v1/tds/export/challan-281",
            params={"financial_year": "2026-27", "format": "csv"},
        )
        self.assertEqual(r_challan_csv.status_code, 200)
        self.assertIn("text/csv", r_challan_csv.headers["content-type"])
        self.assertIn("challan_281_2026-27.csv", r_challan_csv.headers["content-disposition"])
        self.assertIn("2027-04-30", r_challan_csv.text)
        self.assertIn("1000.00", r_challan_csv.text)

        r_challan_json = self.client.get(
            "/api/v1/tds/export/challan-281",
            params={"financial_year": "2026-27", "format": "json"},
        )
        self.assertEqual(r_challan_json.status_code, 200)
        cj = r_challan_json.json()
        self.assertGreaterEqual(len(cj["challan_281_rows"]), 2)
        self.assertEqual(cj["totals"]["total_tds_payable_inr"], "11000.00")
        self.assertIn("total_tds_payable_inr", cj["challan_281_csv"])

        # 6. GET form-26q csv + json + 27q_csv
        r_26q_csv = self.client.get(
            "/api/v1/tds/export/form-26q",
            params={"financial_year": "2026-27", "quarter": "Q3", "format": "csv"},
        )
        self.assertEqual(r_26q_csv.status_code, 200)
        self.assertIn("form_26q_2026-27_Q3.csv", r_26q_csv.headers["content-disposition"])
        self.assertIn("Acme Packaging Pvt Ltd", r_26q_csv.text)
        self.assertIn("BELOW_THRESHOLD", r_26q_csv.text)
        self.assertNotIn("Foreign SaaS Ltd", r_26q_csv.text)

        r_26q_json = self.client.get(
            "/api/v1/tds/export/form-26q",
            params={"financial_year": "2026-27", "format": "json"},
        )
        self.assertEqual(r_26q_json.status_code, 200)
        fj = r_26q_json.json()
        self.assertEqual(fj["safe_end_state"], "needs_review")
        self.assertEqual(fj["entry_count"], 3)
        self.assertEqual(fj["form_26q_entry_count"], 2)
        self.assertEqual(fj["sec_195_review_count"], 1)
        self.assertIn("form_26q_csv", fj)
        self.assertIn("form_27q_review_csv", fj)
        self.assertEqual(fj["total_tds_payable_inr"], "11000.00")
        self.assertEqual(len(fj["vendor_fy_totals"]), 3)

        r_27q_csv = self.client.get(
            "/api/v1/tds/export/form-26q",
            params={"financial_year": "2026-27", "format": "27q_csv"},
        )
        self.assertEqual(r_27q_csv.status_code, 200)
        self.assertIn("form_27q_sec195_2026-27_all.csv", r_27q_csv.headers["content-disposition"])
        self.assertIn("Foreign SaaS Ltd", r_27q_csv.text)

        # 7. DELETE entry -> 200 then 404; totals recomputed
        r_del = self.client.delete(
            f"/api/v1/tds/register/entries/{entry_id}", headers=self.headers
        )
        self.assertEqual(r_del.status_code, 200, r_del.text)
        self.assertEqual(r_del.json()["status"], "deleted")
        r_del_again = self.client.delete(
            f"/api/v1/tds/register/entries/{entry_id}", headers=self.headers
        )
        self.assertEqual(r_del_again.status_code, 404)
        r_entries_after = self.client.get(
            "/api/v1/tds/register/entries", params={"financial_year": "2026-27"}
        )
        self.assertEqual(r_entries_after.json()["count"], 2)

        # 8. Existing /api/v1/tds/meta-check remains 100% functional
        r_meta = self.client.post(
            "/api/v1/tds/meta-check",
            headers=self.headers,
            json={
                "entity_type": "private_limited",
                "vendor_kind": "domestic_agency",
                "invoice_taxable_inr": "35000.00",
                "fy_cumulative_spend_inr": "75000.00",
                "invoice_date": "2026-12-14",
            },
        )
        self.assertEqual(r_meta.status_code, 422)
        self.assertEqual(r_meta.json()["result"]["tds_amount"], "700.00")
        self.assertEqual(r_meta.json()["result"]["prior_spend_catchup_tds"], "1500.00")

    def test_tds_export_header_injection_and_filter_validation(self) -> None:
        malicious_fy = '2026-27"; filename="evil.exe'
        for endpoint in (
            "/api/v1/tds/export/challan-281",
            "/api/v1/tds/export/form-26q",
        ):
            r_inj = self.client.get(endpoint, params={"financial_year": malicious_fy})
            self.assertEqual(r_inj.status_code, 422, r_inj.text)
            self.assertEqual(r_inj.json()["safe_end_state"], "hard_integrity_block")
        r_q9 = self.client.get(
            "/api/v1/tds/export/form-26q", params={"quarter": "Q9"}
        )
        self.assertEqual(r_q9.status_code, 422)
        r_q9_challan = self.client.get(
            "/api/v1/tds/export/challan-281", params={"quarter": "Q9"}
        )
        self.assertEqual(r_q9_challan.status_code, 422)
        r_bad_section = self.client.get(
            "/api/v1/tds/register/entries", params={"section_code": "EVIL"}
        )
        self.assertEqual(r_bad_section.status_code, 422)
        r_bad_fy_entries = self.client.get(
            "/api/v1/tds/register/entries", params={"financial_year": malicious_fy}
        )
        self.assertEqual(r_bad_fy_entries.status_code, 422)
        r_bad_fy_totals = self.client.get(
            "/api/v1/tds/register/vendor-totals", params={"financial_year": malicious_fy}
        )
        self.assertEqual(r_bad_fy_totals.status_code, 422)

        r_empty = self.client.get(
            "/api/v1/tds/export/form-26q", params={"format": "csv"}
        )
        self.assertEqual(r_empty.status_code, 200, r_empty.text)
        self.assertIn(
            'filename="form_26q_all_all.csv"',
            r_empty.headers["content-disposition"],
        )
        self.assertNotIn("__", r_empty.headers["content-disposition"])
        r_empty_281 = self.client.get(
            "/api/v1/tds/export/challan-281", params={"format": "csv"}
        )
        self.assertEqual(r_empty_281.status_code, 200)
        self.assertIn(
            'filename="challan_281_all.csv"',
            r_empty_281.headers["content-disposition"],
        )


if __name__ == "__main__":
    unittest.main()
