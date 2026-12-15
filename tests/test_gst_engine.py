"""Tests for deterministic GST 2.0, RCM, Table 12 HSN validation, and Ledger invariants."""

import unittest
from datetime import date
from decimal import Decimal

from src.engine.gst import compute_apparel_gst, compute_rcm_igst, validate_hsn_digits
from src.engine.ledger import Ledger, UnbalancedVoucherError
from src.export.ca_pack import export_gst_check_csv, serialize_gst_check_pack
from src.ingest.shopify_csv import parse_shopify_orders_csv
from src.schema import Posting, SafeEndState, TaxSupplyType, Voucher


class TestGST2AndLedger(unittest.TestCase):
    def test_apparel_under_2500_intra_state(self) -> None:
        res = compute_apparel_gst(
            mrp=Decimal("1999.00"),
            discount=Decimal("0.00"),
            seller_state="MH",
            buyer_state="MH",
        )
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(res.supply_type, TaxSupplyType.INTRA_STATE)
        self.assertEqual(res.gst_rate, Decimal("0.05"))
        self.assertEqual(res.taxable_value + res.cgst + res.sgst, Decimal("1999.00"))
        self.assertEqual(res.igst, Decimal("0.00"))

    def test_apparel_coupon_cliff_detects_over_tax(self) -> None:
        res = compute_apparel_gst(
            mrp=Decimal("2999.00"),
            discount=Decimal("449.85"),
            seller_state="MH",
            buyer_state="KA",
        )
        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(res.supply_type, TaxSupplyType.INTER_STATE)
        self.assertEqual(res.gst_rate, Decimal("0.05"))
        self.assertEqual(res.over_tax_risk, Decimal("267.46"))
        self.assertTrue(res.metadata.get("coupon_cliff"))

    def test_apparel_mrp_dead_zone(self) -> None:
        res = compute_apparel_gst(
            mrp=Decimal("2799.00"),
            discount=Decimal("0.00"),
            seller_state="DL",
            buyer_state="DL",
        )
        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertTrue(res.metadata.get("dead_zone"))

    def test_invalid_discount_hard_blocks(self) -> None:
        res = compute_apparel_gst(
            mrp=Decimal("1000.00"),
            discount=Decimal("1000.00"),
            seller_state="MH",
            buyer_state="MH",
        )
        self.assertEqual(res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)

    def test_shopify_usd_rcm_18(self) -> None:
        igst = compute_rcm_igst(Decimal("39.00"), Decimal("85.00"))
        self.assertEqual(igst, Decimal("596.70"))

    def test_table_12_hsn_digits(self) -> None:
        under_5cr = Decimal("40000000")
        over_5cr = Decimal("60000000")
        self.assertTrue(validate_hsn_digits("6109", under_5cr, is_b2b=True))
        self.assertFalse(validate_hsn_digits("61", under_5cr, is_b2b=True))
        self.assertTrue(validate_hsn_digits("", under_5cr, is_b2b=False))
        self.assertFalse(validate_hsn_digits("6109", over_5cr, is_b2b=True))
        self.assertTrue(validate_hsn_digits("610910", over_5cr, is_b2b=False))

    def test_ledger_rejects_unbalanced_voucher(self) -> None:
        ledger = Ledger()
        bad = Voucher(
            posting_date=date(2026, 12, 1),
            purpose="Bad entry",
            lines=(
                Posting(account="Bank", dr=Decimal("1000.00")),
                Posting(account="Sales", cr=Decimal("950.00")),
            ),
        )
        with self.assertRaises(UnbalancedVoucherError):
            ledger.post(bad)

        good = ledger.journal(
            posting_date=date(2026, 12, 1),
            purpose="Clean sale",
            Bank=Decimal("1000.00"),
            Sales=Decimal("-1000.00"),
        )
        self.assertEqual(len(good.lines), 2)
        self.assertEqual(len(ledger.trial_balance()), 2)

    def test_shopify_csv_and_export(self) -> None:
        csv_text = (
            "Name,Financial Status,Fulfillment Status,Shipping Province,Subtotal,Discount Amount,Taxes,Total\n"
            "#1001,paid,fulfilled,Maharashtra,1903.81,0.00,95.19,1999.00\n"
        )
        rows = parse_shopify_orders_csv(csv_text)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["total"], Decimal("1999.00"))

        res = compute_apparel_gst(Decimal("1999.00"), Decimal("0.00"), "MH", "MH")
        pack = serialize_gst_check_pack([res])
        self.assertEqual(pack["count"], 1)
        csv_out = export_gst_check_csv([res])
        self.assertIn("auto_verified", csv_out)


if __name__ == "__main__":
    unittest.main()
