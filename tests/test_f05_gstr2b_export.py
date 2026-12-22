"""Sprint W2: F05 GSTR-2B export & GSTR-3B 4(B)(1) regression tests."""

from __future__ import annotations

import json
import unittest
from datetime import date
from decimal import Decimal

from src.engine.gsp_bridge import prepare_gsp_filing_bundle
from src.engine.gstr2b import reconcile_gstr2b
from src.export.ca_pack import export_gstr3b_ca_summary_json
from src.export.gstn_gstr3b import validate_gstn_gstr3b_payload
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.schema import (
    EntityType,
    GSPAuthMode,
    GSPFilingPrepareRequest,
    PurchaseBillDraft,
)

BRAND_GSTIN = "27AABCL1234C1Z4"
VENDOR_GSTIN_MH = "27AABCP3322K1ZI"


class TestF05W2Gstr2BExport(unittest.TestCase):
    def test_blocked_food_credit_uses_4a5_and_4b1_in_ca_summary(self) -> None:
        raw_2b = json.dumps(
            {
                "data": {
                    "gstin": BRAND_GSTIN,
                    "rtnprd": "122026",
                    "docdata": {
                        "b2b": [
                            {
                                "ctin": VENDOR_GSTIN_MH,
                                "trdnm": "Eligible Supplier",
                                "inv": [
                                    {
                                        "inum": "ELIG-2B",
                                        "dt": "05-12-2026",
                                        "itcavl": "Y",
                                        "txval": "10000.00",
                                        "cgst": "500.00",
                                        "sgst": "500.00",
                                        "val": "11000.00",
                                    }
                                ],
                            },
                            {
                                "ctin": "27AABCG5544H1ZM",
                                "trdnm": "Spice Garden",
                                "inv": [
                                    {
                                        "inum": "FOOD-2B",
                                        "dt": "08-12-2026",
                                        "itcavl": "Y",
                                        "txval": "2000.00",
                                        "cgst": "100.00",
                                        "sgst": "100.00",
                                        "val": "2200.00",
                                    }
                                ],
                            },
                        ]
                    },
                }
            }
        )
        bills = [
            PurchaseBillDraft(
                bill_id="E1",
                vendor_name="Eligible Supplier",
                vendor_gstin=VENDOR_GSTIN_MH,
                invoice_no="ELIG-2B",
                invoice_date=date(2026, 12, 5),
                hsn_or_sac="6109",
                taxable_value=Decimal("10000.00"),
                cgst=Decimal("500.00"),
                sgst=Decimal("500.00"),
                total_amount=Decimal("11000.00"),
                founder_approved=True,
            ),
            PurchaseBillDraft(
                bill_id="F1",
                vendor_name="Spice Garden",
                vendor_gstin="27AABCG5544H1ZM",
                invoice_no="FOOD-2B",
                invoice_date=date(2026, 12, 8),
                hsn_or_sac="996331",
                description="Team Lunch Food & Beverages",
                taxable_value=Decimal("2000.00"),
                cgst=Decimal("100.00"),
                sgst=Decimal("100.00"),
                total_amount=Decimal("2200.00"),
                founder_approved=True,
            ),
        ]
        recon = reconcile_gstr2b(
            parse_gstr2b_json(raw_2b),
            bills,
            brand_state="MH",
            brand_gstin=BRAND_GSTIN,
            booking_date=date(2026, 12, 14),
        )
        summary = export_gstr3b_ca_summary_json(recon, brand_gstin=BRAND_GSTIN)
        self.assertEqual(
            summary["gstr3b_tables"]["table_4_b_1_sec_17_5_reversal"], "200.00"
        )
        self.assertEqual(recon.safe_claimable_itc_table_4a5, Decimal("1000.00"))

    def test_prepare_gstr3b_payload_is_schema_valid_with_4b1(self) -> None:
        prep = prepare_gsp_filing_bundle(
            GSPFilingPrepareRequest(
                taxpayer_gstin=BRAND_GSTIN,
                entity_type=EntityType.PROPRIETORSHIP,
                return_period="122026",
                auth_mode=GSPAuthMode.EVC_OTP,
                direct_gstr2b_itc_cgst=Decimal("500.00"),
                direct_gstr2b_itc_sgst=Decimal("500.00"),
                direct_gstr2b_inelig_cgst=Decimal("100.00"),
                direct_gstr2b_inelig_sgst=Decimal("100.00"),
            )
        )
        self.assertEqual(validate_gstn_gstr3b_payload(prep.gstr3b_payload), [])


if __name__ == "__main__":
    unittest.main()
