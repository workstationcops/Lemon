"""One marketplace order in two files counts once."""

from __future__ import annotations

import unittest
from decimal import Decimal

from checks.fixed_day import hold_december_2026 as setUpModule  # noqa: F401
from checks.sandbox import sandbox
from src.db.store import WorkspaceStore
from src.engine.marketplace_sales import build_marketplace_gst_sales, rows_from_channel_sales
from src.ingest.quick_commerce_csv import parse_meesho_sales_csv

GSTIN = "27AABCL1234C1Z4"
REPORT = (
    "sub_order_num,Invoice Number,order_date,Order Status,end_customer_state_new,HSN Code,"
    "Quantity,total_taxable_sale_value,GST Rate,CGST,SGST,IGST\n"
    "MS-1,INV-1,2026-12-03,Delivered,Karnataka,610910,5,6000.00,5,0.00,0.00,300.00\n"
    "MS-4,INV-4,2026-12-05,RTO,Karnataka,610910,2,2400.00,5,0.00,0.00,120.00\n"
)
RETURNS_HEADER = (
    "sub_order_num,order_date,cancel_return_date,end_customer_state_new,hsn_code,quantity,"
    "gst_rate,total_taxable_sale_value,igst,cgst,sgst\n"
)
SAME_RETURN = RETURNS_HEADER + "MS-4,2026-12-05,2026-12-12,Karnataka,610910,2,5,2400.00,120.00,0,0\n"
SMALLER_RETURN = RETURNS_HEADER + "MS-4,2026-12-05,2026-12-12,Karnataka,610910,1,5,1200.00,60.00,0,0\n"
OTHER_RETURN = RETURNS_HEADER + "MS-9,2026-12-02,2026-12-11,Karnataka,610910,1,5,1200.00,60.00,0,0\n"


class MarketplaceOrdersOnceTests(unittest.TestCase):
    def saved(self, *files: str):
        with sandbox() as folder:
            store = WorkspaceStore(folder / "lemon.db")
            run = None
            for text in files:
                sales = build_marketplace_gst_sales(
                    rows_from_channel_sales(parse_meesho_sales_csv(text, seller_state="MH").rows),
                    channel_label="Meesho",
                    brand_gstin=GSTIN,
                    brand_state="MH",
                )
                run = store.save_marketplace_sales_run(
                    channel="meesho",
                    return_period="122026",
                    outward_lines=sales.lines_by_period["122026"],
                    gst_problems=sales.problems_by_period.get("122026", ()),
                )
            assert run is not None
            return run

    def returned(self, run) -> Decimal:
        return sum(
            (line.taxable_value for line in run.outward_lines if "credit" in line.supply_kind),
            Decimal("0.00"),
        )

    def test_a_return_in_both_files_counts_once_in_either_order(self) -> None:
        for files in ((REPORT, SAME_RETURN), (SAME_RETURN, REPORT), (REPORT, SAME_RETURN, REPORT)):
            run = self.saved(*files)
            self.assertEqual(self.returned(run), Decimal("2400.00"))
            self.assertEqual(run.summary["gst_problems"], [])
            self.assertEqual(run.summary["invoices_total"], 2)

    def test_a_return_that_only_one_file_has_still_counts(self) -> None:
        run = self.saved(REPORT, OTHER_RETURN)
        self.assertEqual(self.returned(run), Decimal("3600.00"))

    def test_different_amounts_are_counted_once_and_asked_about(self) -> None:
        run = self.saved(REPORT, SMALLER_RETURN)
        self.assertEqual(self.returned(run), Decimal("2400.00"))
        codes = [problem["code"] for problem in run.summary["gst_problems"]]
        self.assertEqual(codes, ["MARKETPLACE_FILES_DISAGREE"])

    def test_two_returns_with_their_own_credit_note_numbers_both_count(self) -> None:
        header = REPORT.splitlines()[0] + ",Credit Note No\n"
        two = header + (
            "MS-7,INV-7,2026-12-05,Return,Karnataka,610910,1,1200.00,5,0,0,60.00,MCN-1\n"
            "MS-7,INV-7,2026-12-06,Return,Karnataka,610910,1,1200.00,5,0,0,60.00,MCN-2\n"
        )
        self.assertEqual(self.returned(self.saved(two)), Decimal("2400.00"))


if __name__ == "__main__":
    unittest.main()
