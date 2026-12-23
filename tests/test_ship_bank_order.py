"""Sprint ship-accept tests: bank statements in any row order and plain balance mismatch wording."""

from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal

from src.engine.bank_recon import reconcile_bank_statement
from src.ingest.bank_csv import (
    infer_opening_balance,
    load_sample_bank_bundle,
    parse_bank_statement_csv,
)
from src.schema import (
    BankRailType,
    BankReconRequest,
    BankReconResult,
    ExpectedBankFlow,
    SafeEndState,
)


def _mismatch_codes(result: BankReconResult) -> set[str]:
    return {e.code for e in result.exceptions}


class TestShipBankOrder(unittest.TestCase):
    def test_1_two_row_file_newest_first_orders_oldest_first(self) -> None:
        csv_text = (
            "Txn ID,Date,Narration,Debit,Credit,Balance\n"
            "T2,2026-12-02,VENDOR PAYMENT,5000.00,,105000.00\n"
            "T1,2026-12-01,RAZORPAY SETTLEMENT,,10000.00,110000.00\n"
        )
        rows, errors = parse_bank_statement_csv(csv_text)
        self.assertEqual(errors, [])
        self.assertEqual([r.txn_id for r in rows], ["T1", "T2"])
        self.assertEqual(infer_opening_balance(rows), Decimal("100000.00"))
        res = reconcile_bank_statement(
            BankReconRequest(
                brand_name="Order Brand",
                bank_name="HDFC Bank",
                rail=BankRailType.CSV_STATEMENT_UPLOAD,
                opening_balance=Decimal("100000.00"),
                statement_csv=csv_text,
            )
        )
        self.assertNotIn("BANK_RUNNING_BALANCE_MISMATCH", _mismatch_codes(res))
        self.assertEqual(res.computed_closing_balance, Decimal("105000.00"))

    def test_2_two_row_file_oldest_first_gets_same_result(self) -> None:
        csv_text = (
            "Txn ID,Date,Narration,Debit,Credit,Balance\n"
            "T1,2026-12-01,RAZORPAY SETTLEMENT,,10000.00,110000.00\n"
            "T2,2026-12-02,VENDOR PAYMENT,5000.00,,105000.00\n"
        )
        rows, errors = parse_bank_statement_csv(csv_text)
        self.assertEqual(errors, [])
        self.assertEqual([r.txn_id for r in rows], ["T1", "T2"])
        self.assertEqual(infer_opening_balance(rows), Decimal("100000.00"))
        res = reconcile_bank_statement(
            BankReconRequest(
                brand_name="Order Brand",
                bank_name="HDFC Bank",
                rail=BankRailType.CSV_STATEMENT_UPLOAD,
                opening_balance=Decimal("100000.00"),
                statement_csv=csv_text,
            )
        )
        self.assertNotIn("BANK_RUNNING_BALANCE_MISMATCH", _mismatch_codes(res))
        self.assertEqual(res.computed_closing_balance, Decimal("105000.00"))

    def test_3_sample_hdfc_and_reversed_sample_match_same(self) -> None:
        bundle = load_sample_bank_bundle()
        meta = bundle["bank_meta"]
        expected = [
            ExpectedBankFlow.model_validate(flow)
            for flow in bundle["expected_flows"]
        ]
        sample_csv = bundle["statement_csv"]
        lines = sample_csv.strip().splitlines()
        reversed_csv = "\n".join([lines[0], *reversed(lines[1:])]) + "\n"

        def run(csv_text: str) -> object:
            return reconcile_bank_statement(
                BankReconRequest(
                    brand_name=bundle["brand_name"],
                    bank_name=meta["bank_name"],
                    account_masked=meta["account_masked"],
                    rail=BankRailType.CSV_STATEMENT_UPLOAD,
                    opening_balance=Decimal(meta["opening_balance"]),
                    closing_balance=Decimal(meta["closing_balance"]),
                    statement_csv=csv_text,
                    expected_flows=expected,
                )
            )

        original = run(sample_csv)
        reversed_res = run(reversed_csv)
        for field in (
            "safe_end_state",
            "rows_processed",
            "matched_count",
            "unmatched_suspense_count",
            "unmatched_suspense_inr",
            "computed_closing_balance",
            "bank_fee_unverified_gst_itc_inr",
        ):
            self.assertEqual(
                getattr(original, field), getattr(reversed_res, field), field
            )
        self.assertNotIn("BANK_RUNNING_BALANCE_MISMATCH", _mismatch_codes(original))
        self.assertNotIn(
            "BANK_RUNNING_BALANCE_MISMATCH", _mismatch_codes(reversed_res)
        )
        self.assertEqual(
            [line.txn_id for line in original.lines],
            [line.txn_id for line in reversed_res.lines],
        )

    def test_4_newest_first_with_one_changed_balance_has_plain_mismatch(self) -> None:
        csv_text = (
            "Txn ID,Date,Narration,Debit,Credit,Balance\n"
            "T3,2026-12-03,SMS CHARGES,2000.00,,103000.00\n"
            "T2,2026-12-02,VENDOR PAYMENT,5000.00,,115000.00\n"
            "T1,2026-12-01,RAZORPAY SETTLEMENT,,10000.00,110000.00\n"
        )
        res = reconcile_bank_statement(
            BankReconRequest(
                brand_name="Order Brand",
                bank_name="HDFC Bank",
                rail=BankRailType.CSV_STATEMENT_UPLOAD,
                opening_balance=Decimal("100000.00"),
                statement_csv=csv_text,
            )
        )
        self.assertEqual(res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        mismatches = [
            e for e in res.exceptions if e.code == "BANK_RUNNING_BALANCE_MISMATCH"
        ]
        self.assertEqual(len(mismatches), 1)
        mismatch = mismatches[0]
        self.assertEqual(
            mismatch.narration,
            "The balance on 02 Dec 2026 does not add up: the statement shows Rs 115000.00, "
            "but the rows before it give Rs 105000.00. A row may be missing from the file.",
        )
        dumped = mismatch.model_dump_json()
        for forbidden in ("tampering", "drift", "T2"):
            self.assertNotIn(forbidden, dumped)

    def test_5_one_day_equal_dates_newest_first_ordered_by_balance(self) -> None:
        csv_text = (
            "Txn ID,Date,Narration,Debit,Credit,Balance\n"
            "TC,2026-12-05,SMS CHARGES,2000.00,,103000.00\n"
            "TB,2026-12-05,VENDOR PAYMENT,5000.00,,105000.00\n"
            "TA,2026-12-05,RAZORPAY SETTLEMENT,,10000.00,110000.00\n"
        )
        rows, errors = parse_bank_statement_csv(csv_text)
        self.assertEqual(errors, [])
        self.assertEqual([r.txn_id for r in rows], ["TA", "TB", "TC"])
        self.assertEqual(infer_opening_balance(rows), Decimal("100000.00"))

    def test_6_no_balance_column_descending_dates_becomes_oldest_first(self) -> None:
        csv_text = (
            "Txn ID,Date,Narration,Debit,Credit\n"
            "T3,2026-12-03,SMS CHARGES,2000.00,\n"
            "T2,2026-12-02,VENDOR PAYMENT,5000.00,\n"
            "T1,2026-12-01,RAZORPAY SETTLEMENT,,10000.00\n"
        )
        rows, errors = parse_bank_statement_csv(csv_text)
        self.assertEqual(errors, [])
        self.assertEqual(
            [(r.txn_id, r.txn_date) for r in rows],
            [
                ("T1", date(2026, 12, 1)),
                ("T2", date(2026, 12, 2)),
                ("T3", date(2026, 12, 3)),
            ],
        )


if __name__ == "__main__":
    unittest.main()
