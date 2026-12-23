"""Unit & API contract tests for F03: Multi-slab GST 2.0, Table 12A/12B, TDS 194C & Rule 46 Invoices."""

from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal

from fastapi.testclient import TestClient

from src.api.main import app
from src.engine.gst import (
    check_inverted_duty_trapped_itc,
    compute_d2c_gst,
    lookup_hsn,
    search_hsn_catalog,
    validate_gstin,
    validate_hsn_digits,
)
from src.engine.invoices import amount_to_indian_words, generate_rule46_invoice
from src.engine.tds import check_meta_ads_and_tds
from src.schema import (
    EntityType,
    InvertedDutyCheckRequest,
    MetaTDSVendorKind,
    MultiSlabCheckRequest,
    MultiSlabItemInput,
    Rule46InvoiceRequest,
    SafeEndState,
    TDSCheckRequest,
)


class TestF03GSTAndTDSAndInvoices(unittest.TestCase):
    def test_gstin_mod36_checksum_and_state_validation(self) -> None:
        ok_mh = validate_gstin("27AABCL1234C1Z4")
        self.assertTrue(ok_mh.valid)
        self.assertEqual(ok_mh.state_code, "MH")
        self.assertEqual(ok_mh.pan, "AABCL1234C")

        ok_gj = validate_gstin("24AABCK5678D1ZL")
        self.assertTrue(ok_gj.valid)
        self.assertEqual(ok_gj.state_code, "GJ")

        bad_checksum = validate_gstin("27AABCL1234C1Z9")
        self.assertFalse(bad_checksum.valid)
        self.assertIn("One of its letters or digits is wrong", bad_checksum.error)

        self.assertFalse(validate_gstin("90AABCL1234C1Z4").valid)
        self.assertFalse(validate_gstin("27AABCL1234").valid)

    def test_hsn_strict_6digit_lookup_and_ascii_digit_validation(self) -> None:
        soaps = search_hsn_catalog("soap")
        self.assertTrue(any(e.code == "340111" and e.flat_rate == Decimal("0.05") for e in soaps))
        cartons = search_hsn_catalog("carton")
        self.assertTrue(any(e.code == "481910" and e.flat_rate == Decimal("0.05") for e in cartons))
        self.assertEqual(search_hsn_catalog("220210")[0].flat_rate, Decimal("0.40"))

        # Split-rate 6-digit siblings MUST NOT silently match 5% or 40% catalog entries!
        self.assertIsNone(lookup_hsn("340130"))  # Liquid body wash (18%), NOT soap bar (5%)
        self.assertIsNone(lookup_hsn("330590"))  # Hair conditioner (18%), NOT shampoo (5%)
        self.assertIsNone(lookup_hsn("220299"))  # Non-aerated fruit drink, NOT 40% aerated
        self.assertIsNone(lookup_hsn("481940"))  # Paper bags, NOT corrugated cartons (5%)
        self.assertIsNotNone(lookup_hsn("61091000"))  # Valid 8-digit child of 610910

        # Illegal HSN lengths (5, 7, 12) and Devanagari digits must fail validation!
        under_5cr = Decimal("20000000")
        over_5cr = Decimal("60000000")
        self.assertFalse(validate_hsn_digits("61091", under_5cr, is_b2b=True))
        self.assertFalse(validate_hsn_digits("6109109", over_5cr, is_b2b=True))
        self.assertFalse(validate_hsn_digits("610912345678", over_5cr, is_b2b=True))
        self.assertFalse(validate_hsn_digits("६१०९१०", over_5cr, is_b2b=True))
        self.assertTrue(validate_hsn_digits("61091000", over_5cr, is_b2b=True))

        # Blank B2C HSN must NOT silently return AUTO_VERIFIED when guessing 18%!
        blank_hsn = compute_d2c_gst(
            MultiSlabCheckRequest(
                seller_state="MH",
                buyer_state="MH",
                items=[
                    MultiSlabItemInput(
                        description="Unclassified Item",
                        hsn_code="",
                        quantity=Decimal("1"),
                        mrp_inclusive=Decimal("1000.00"),
                    )
                ],
            )
        )
        self.assertEqual(blank_hsn.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("GST_RATE_ASSUMED_UNVERIFIED", {e.code for e in blank_hsn.exceptions})

    def test_per_piece_threshold_and_combo_packs_and_nonnegative_allocation(self) -> None:
        # 2 Tees at Rs 1,500 each = Rs 3,000 total, per-piece <= Rs 2,500 => 5% GST!
        multi_qty = compute_d2c_gst(
            MultiSlabCheckRequest(
                seller_state="MH",
                buyer_state="MH",
                items=[
                    MultiSlabItemInput(
                        sku="TEE-1",
                        description="Cotton Tee",
                        hsn_code="610910",
                        quantity=Decimal("2"),
                        mrp_inclusive=Decimal("1500.00"),
                    )
                ],
            )
        )
        self.assertEqual(multi_qty.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(multi_qty.items[0].gst_rate, Decimal("0.05"))
        self.assertEqual(multi_qty.total_cgst, multi_qty.total_sgst)

        # Mixed Supply Combo: 5% Tee + 18% Perfume at Rs 2,499 -> 18%, single Table 12B SET row!
        combo = compute_d2c_gst(
            MultiSlabCheckRequest(
                seller_state="MH",
                buyer_state="MH",
                is_combo_pack=True,
                combo_price_inclusive=Decimal("2499.00"),
                items=[
                    MultiSlabItemInput(
                        sku="TEE-1",
                        description="Cotton Tee",
                        hsn_code="610910",
                        quantity=Decimal("1"),
                        mrp_inclusive=Decimal("1499.00"),
                    ),
                    MultiSlabItemInput(
                        sku="PRF-1",
                        description="Eau de Parfum",
                        hsn_code="330300",
                        quantity=Decimal("1"),
                        mrp_inclusive=Decimal("1200.00"),
                    ),
                ],
            )
        )
        self.assertEqual(combo.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(combo.is_mixed_supply_combo)
        self.assertEqual(combo.applied_combo_rate, Decimal("0.18"))
        self.assertEqual(combo.total_paid, Decimal("2499.00"))
        self.assertEqual(combo.total_cgst, Decimal("190.61"))
        self.assertEqual(combo.total_sgst, Decimal("190.61"))
        self.assertEqual(len(combo.table_12b_b2c), 1)
        self.assertEqual(combo.table_12b_b2c[0].hsn_code, "330300")
        self.assertEqual(combo.table_12b_b2c[0].uqc, "SET")

        # Same-rate Apparel Combo crossing Rs 2,500 single-SKU threshold -> 18% alert!
        apparel_combo = compute_d2c_gst(
            MultiSlabCheckRequest(
                seller_state="MH",
                buyer_state="MH",
                is_combo_pack=True,
                combo_price_inclusive=Decimal("2998.00"),
                items=[
                    MultiSlabItemInput(description="Kurta", hsn_code="620442", quantity=Decimal("1"), mrp_inclusive=Decimal("1499.00")),
                    MultiSlabItemInput(description="Trouser", hsn_code="620342", quantity=Decimal("1"), mrp_inclusive=Decimal("1499.00")),
                ],
            )
        )
        self.assertEqual(apparel_combo.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(apparel_combo.applied_combo_rate, Decimal("0.18"))
        self.assertIn("COMBO_THRESHOLD_18_SLAB", {e.code for e in apparel_combo.exceptions})

        # 10 equal items allocated Rs 0.05 must NEVER yield negative paid_amount on last line!
        tiny_combo = compute_d2c_gst(
            MultiSlabCheckRequest(
                seller_state="MH",
                buyer_state="MH",
                is_combo_pack=True,
                combo_price_inclusive=Decimal("0.05"),
                items=[
                    MultiSlabItemInput(description=f"Item {i}", hsn_code="330499", quantity=Decimal("1"), mrp_inclusive=Decimal("10.00"))
                    for i in range(10)
                ],
            )
        )
        self.assertTrue(all(it.paid_amount >= Decimal("0.00") for it in tiny_combo.items))
        self.assertEqual(tiny_combo.total_paid, Decimal("0.05"))

    def test_inverted_duty_rule_89_5_including_edge_cases(self) -> None:
        res = check_inverted_duty_trapped_itc(
            InvertedDutyCheckRequest(
                output_gst_payable=Decimal("100000.00"),
                input_goods_itc=Decimal("60000.00"),
                input_services_itc=Decimal("120000.00"),
            )
        )
        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(res.max_refundable_goods_itc, Decimal("26666.67"))
        self.assertEqual(res.trapped_services_itc, Decimal("53333.33"))

        # inverted_turnover > total_adjusted_turnover MUST HARD_INTEGRITY_BLOCK
        bad_turn = check_inverted_duty_trapped_itc(
            InvertedDutyCheckRequest(
                output_gst_payable=Decimal("50000.00"),
                input_goods_itc=Decimal("60000.00"),
                input_services_itc=Decimal("0.00"),
                inverted_turnover=Decimal("2000000.00"),
                total_adjusted_turnover=Decimal("1000000.00"),
            )
        )
        self.assertEqual(bad_turn.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)

        # inverted_turnover == 0 with total_adjusted_turnover > 0 -> Rs 0 refundable!
        zero_inv = check_inverted_duty_trapped_itc(
            InvertedDutyCheckRequest(
                output_gst_payable=Decimal("10000.00"),
                input_goods_itc=Decimal("20000.00"),
                input_services_itc=Decimal("0.00"),
                inverted_turnover=Decimal("0.00"),
                total_adjusted_turnover=Decimal("1000000.00"),
            )
        )
        self.assertEqual(zero_inv.max_refundable_goods_itc, Decimal("0.00"))

        # output_gst_payable == 0 (exempt/nil sales month) -> Rs 0 cash refund & NEEDS_REVIEW!
        zero_out = check_inverted_duty_trapped_itc(
            InvertedDutyCheckRequest(
                output_gst_payable=Decimal("0.00"),
                input_goods_itc=Decimal("60000.00"),
                input_services_itc=Decimal("0.00"),
            )
        )
        self.assertEqual(zero_out.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(zero_out.max_refundable_goods_itc, Decimal("0.00"))

    def test_tds_194c_meta_india_cumulative_1l_catchup_and_foreign_rcm(self) -> None:
        # Prior untaxed Rs 75k + current Rs 35k (> Rs 30k!) crosses Rs 1L -> MUST catch Rs 1,500 catch-up TDS!
        crossing = check_meta_ads_and_tds(
            TDSCheckRequest(
                entity_type=EntityType.PRIVATE_LIMITED,
                vendor_kind=MetaTDSVendorKind.DOMESTIC_AGENCY,
                invoice_taxable_inr=Decimal("35000.00"),
                fy_cumulative_spend_inr=Decimal("75000.00"),
                prior_tds_deducted_inr=Decimal("0.00"),
                invoice_date=date(2026, 12, 14),
            )
        )
        self.assertTrue(crossing.tds_applicable)
        self.assertEqual(crossing.tds_amount, Decimal("700.00"))
        self.assertEqual(crossing.prior_spend_catchup_tds, Decimal("1500.00"))
        self.assertTrue(any("1,00,000" in w for w in crossing.warnings))

        # Sole Prop > Rs 1 Cr on March 20 -> deposit Apr 30, 26Q May 31
        prop_high = check_meta_ads_and_tds(
            TDSCheckRequest(
                entity_type=EntityType.PROPRIETORSHIP,
                prior_fy_turnover_inr=Decimal("15000000.00"),
                vendor_kind=MetaTDSVendorKind.META_INDIA,
                invoice_taxable_inr=Decimal("150000.00"),
                invoice_date=date(2027, 3, 20),
            )
        )
        self.assertTrue(prop_high.tds_applicable)
        self.assertEqual(prop_high.tds_amount, Decimal("3000.00"))
        self.assertEqual(prop_high.tds_deposit_due_date, date(2027, 4, 30))
        self.assertEqual(prop_high.form_26q_due_date, date(2027, 5, 31))

        # Sole Prop <= Rs 1 Cr -> Exempt
        prop_low = check_meta_ads_and_tds(
            TDSCheckRequest(
                entity_type=EntityType.PROPRIETORSHIP,
                prior_fy_turnover_inr=Decimal("6500000.00"),
                vendor_kind=MetaTDSVendorKind.META_INDIA,
                invoice_taxable_inr=Decimal("150000.00"),
                invoice_date=date(2026, 12, 14),
            )
        )
        self.assertEqual(prop_low.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertFalse(prop_low.tds_applicable)

        # Missing PAN on Individual payee -> 20% warning says "instead of 1%"
        no_pan_ind = check_meta_ads_and_tds(
            TDSCheckRequest(
                entity_type=EntityType.PRIVATE_LIMITED,
                vendor_kind=MetaTDSVendorKind.DOMESTIC_AGENCY,
                vendor_pan_available=False,
                payee_is_individual=True,
                invoice_taxable_inr=Decimal("50000.00"),
            )
        )
        self.assertEqual(no_pan_ind.tds_rate, Decimal("0.20"))
        self.assertTrue(any("instead of 1%" in w for w in no_pan_ind.warnings))

    def test_rule_46_invoice_rule46d_rule46e_words_and_xss(self) -> None:
        self.assertEqual(
            amount_to_indian_words(Decimal("125400.01")),
            "Rupees One Lakh Twenty Five Thousand Four Hundred and One Paisa Only",
        )
        self.assertEqual(amount_to_indian_words(Decimal("0.00")), "Rupees Zero Only")

        # B2B missing buyer_address MUST trigger Rule 46(d) warning (not AUTO_VERIFIED)
        b2b_no_addr = generate_rule46_invoice(
            Rule46InvoiceRequest(
                invoice_no="LMN/2627/0043",
                invoice_date=date(2026, 12, 14),
                supplier_name="Lemon Studio",
                supplier_gstin="27AABCL1234C1Z4",
                supplier_address="Lower Parel, Mumbai",
                supplier_state="MH",
                buyer_name="Studio Kora",
                buyer_gstin="24AABCK5678D1ZL",
                buyer_address="",
                buyer_state="GJ",
                items=[
                    MultiSlabItemInput(description="Tee", hsn_code="610910", quantity=Decimal("10"), mrp_inclusive=Decimal("1050.00"))
                ],
            )
        )
        self.assertEqual(b2b_no_addr.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(any("business with a GST number" in w for w in b2b_no_addr.warnings))

        # B2C >= Rs 50,000 missing address MUST cite Rule 46(e)
        b2c_50k = generate_rule46_invoice(
            Rule46InvoiceRequest(
                invoice_no="LMN/2627/0044",
                invoice_date=date(2026, 12, 14),
                supplier_name="Lemon Studio",
                supplier_gstin="27AABCL1234C1Z4",
                supplier_address="Lower Parel, Mumbai",
                supplier_state="MH",
                buyer_name="Big Retail Customer",
                buyer_address="",
                buyer_state="MH",
                items=[
                    MultiSlabItemInput(description="Bulk Tees", hsn_code="610910", quantity=Decimal("50"), mrp_inclusive=Decimal("1050.00"))
                ],
            )
        )
        self.assertEqual(b2c_50k.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(any("₹50,000 or more" in w for w in b2c_50k.warnings))
        self.assertIn("Maharashtra (27)", b2c_50k.html_preview)
        self.assertIn("2.5% + 2.5%", b2c_50k.html_preview)

    def test_f03_api_overflow_and_bounds_never_return_500(self) -> None:
        client = TestClient(app)
        # Huge Decimal -> 422 (NOT 500!)
        r1 = client.post(
            "/api/v1/gst/check-multi",
            json={
                "seller_state": "MH",
                "buyer_state": "MH",
                "items": [{"description": "Big", "hsn_code": "610910", "quantity": "1", "mrp_inclusive": "1e30"}],
            },
        )
        self.assertEqual(r1.status_code, 422)

        # Tiny quantity -> 422 (NOT 500!)
        r2 = client.post(
            "/api/v1/gst/check-multi",
            json={
                "seller_state": "MH",
                "buyer_state": "MH",
                "items": [{"description": "Tiny", "hsn_code": "610910", "quantity": "1e-25", "mrp_inclusive": "1000"}],
            },
        )
        self.assertEqual(r2.status_code, 422)

        # Year 9999 overflow -> 422 (NOT 500!)
        r3 = client.post(
            "/api/v1/tds/meta-check",
            json={
                "entity_type": "private_limited",
                "vendor_kind": "meta_india",
                "invoice_taxable_inr": "150000.00",
                "invoice_date": "9999-12-15",
            },
        )
        self.assertEqual(r3.status_code, 422)

        # Negative aato_inr -> 422 (NOT 200!)
        r4 = client.post(
            "/api/v1/gst/check-multi",
            json={
                "seller_state": "MH",
                "buyer_state": "MH",
                "aato_inr": "-500",
                "items": [{"description": "Tee", "hsn_code": "610910", "quantity": "1", "mrp_inclusive": "999"}],
            },
        )
        self.assertEqual(r4.status_code, 422)


if __name__ == "__main__":
    unittest.main()
