"""Sprint W2: F13 ROC ₹10 Cr / ₹100 Cr small-company thresholds."""

from __future__ import annotations

import unittest

from src.engine.roc_dataroom import evaluate_roc_compliance, load_sample_roc_bundle
from src.schema import ROCComplianceRequest


class TestF13W2ROCSmallCompany(unittest.TestCase):
    def test_small_company_thresholds_10cr_100cr(self) -> None:
        preset = dict(
            load_sample_roc_bundle()["presets"]["pvt_ltd_clean_all_filed"]
        )
        small = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(
                {
                    **preset,
                    "paid_up_capital_inr": "80000000.00",
                    "turnover_inr": "800000000.00",
                }
            )
        )
        self.assertTrue(small.is_small_company)
        self.assertEqual(small.annual_return_form, "MGT-7A")

        not_small = evaluate_roc_compliance(
            ROCComplianceRequest.model_validate(
                {
                    **preset,
                    "paid_up_capital_inr": "110000000.00",
                    "turnover_inr": "800000000.00",
                }
            )
        )
        self.assertFalse(not_small.is_small_company)
        self.assertEqual(not_small.annual_return_form, "MGT-7")


if __name__ == "__main__":
    unittest.main()
