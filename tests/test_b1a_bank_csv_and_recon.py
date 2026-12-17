"""Unit and API tests for Sprint B1a (Top-6 bank CSVs, CC/OD, bank-charge ITC, live sync disabled)."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.ai.banking_feed import BankingFeedClient, LIVE_BANKING_FEED_ENABLED
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.bank_recon import reconcile_bank_statement
from src.ingest.bank_csv import detect_bank_csv_format, parse_bank_statement_csv
from src.schema import (
    BankGstr2bInvoice,
    BankMatchStatus,
    BankRailType,
    BankReconRequest,
    BankStatementRow,
    BankSuspenseResolution,
    ExpectedBankFlow,
    SafeEndState,
)

HDFC_GSTIN = "27AAACH2702H1Z0"


def _tb_map(res: object) -> dict[str, object]:
    return {p.account: p for p in res.trial_balance}  # type: ignore[attr-defined]


def _dr_cr_equal(test: unittest.TestCase, res: object) -> None:
    tb = res.trial_balance  # type: ignore[attr-defined]
    dr = sum((p.dr for p in tb), Decimal("0.00"))
    cr = sum((p.cr for p in tb), Decimal("0.00"))
    test.assertEqual(dr, cr)


class TestB1aBankCsvAndRecon(unittest.TestCase):
    def test_hdfc_bank_csv_preamble_separator_footer_and_format(self) -> None:
        csv_text = (
            "\ufeffHDFC BANK LTD\n"
            "Account No : 50200012345678\n"
            "Statement From : 01/12/2026 To 31/12/2026\n"
            "****************************************\n"
            "Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance\n"
            "05/12/26,NEFT\u00a0CR-RAZORPAY-RZP001,UTR12345,05/12/26,,5000.00,105000.00\n"
            "06/12/26,HDFC BANK SMS CHARGES INCL GST,CHG001,06/12/26,118.00,,104882.00\n"
            "STATEMENT SUMMARY\n"
            "Total Withdrawal,118.00\n"
        )
        rows, errors = parse_bank_statement_csv(csv_text)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].txn_id, "ROW-001")
        self.assertEqual(rows[0].txn_date, date(2026, 12, 5))
        self.assertEqual(rows[0].narration, "NEFT CR-RAZORPAY-RZP001")
        self.assertEqual(rows[0].utr, "UTR12345")
        self.assertEqual(rows[0].debit, Decimal("0.00"))
        self.assertEqual(rows[0].credit, Decimal("5000.00"))
        self.assertEqual(rows[0].balance, Decimal("105000.00"))
        self.assertEqual(rows[1].txn_id, "ROW-002")
        self.assertEqual(rows[1].debit, Decimal("118.00"))
        self.assertEqual(rows[1].balance, Decimal("104882.00"))
        self.assertEqual(detect_bank_csv_format(csv_text), "hdfc")

    def test_icici_bank_csv_leading_blank_separate_and_combined_drcr(self) -> None:
        separate_csv = """ICICI Bank Ltd
Account No : 000401234567
Statement of Account
,S No,Value Date,Transaction Date,Cheque/Ref No,Transaction Remarks,Withdrawal Amount (INR ),Deposit Amount (INR ),Balance (INR)
,1,05/12/2026,05/12/2026,UTR001,NEFT CR-RZP,1000.00,,49000.00
,2,06/12/2026,06/12/2026,UTR002,UPI DR-VENDOR,,500.00,49500.00
Generated on 31/12/2026
"""
        rows, errors = parse_bank_statement_csv(separate_csv)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].txn_id, "1")
        self.assertEqual(rows[0].debit, Decimal("1000.00"))
        self.assertEqual(rows[0].credit, Decimal("0.00"))
        self.assertEqual(rows[1].credit, Decimal("500.00"))
        self.assertEqual(rows[1].balance, Decimal("49500.00"))
        self.assertEqual(detect_bank_csv_format(separate_csv), "icici")

        combined_csv = """ICICI BANK
Account Number : 000401234567
Date,Narration,Reference,Transaction Amount(INR),Cr/Dr,Balance (INR)
05/12/2026,NEFT CR-RAZORPAY,UTR001,"5,000.00",Cr,55000.00
06/12/2026,ICICI BANK SMS CHARGES INCL GST,CHG002,"118.00",Dr,54882.00
"""
        c_rows, c_errors = parse_bank_statement_csv(combined_csv)
        self.assertEqual(c_errors, [])
        self.assertEqual(len(c_rows), 2)
        self.assertEqual(c_rows[0].debit, Decimal("0.00"))
        self.assertEqual(c_rows[0].credit, Decimal("5000.00"))
        self.assertEqual(c_rows[1].debit, Decimal("118.00"))
        self.assertEqual(c_rows[1].credit, Decimal("0.00"))
        self.assertEqual(c_rows[1].balance, Decimal("54882.00"))
        self.assertEqual(detect_bank_csv_format(combined_csv), "icici")

    def test_sbi_bank_csv_preamble_indian_commas_space_dates_and_tab_delimiter(self) -> None:
        tab_csv = (
            "State Bank of India\n"
            "Account No: 1234567890\n"
            "Statement of Account\n"
            "Sl. No.\tTxn Date\tValue Date\tDescription\tRef No./Cheque No.\tDebit\tCredit\tBalance\n"
            '1\t5 Dec 2026\t5 Dec 2026\tNEFT CR-RAZORPAY\tUTR001\t\t"1,05,000.00"\t"2,05,000.00"\n'
            '2\t6 Dec 2026\t6 Dec 2026\tSBI BANK AMC CHARGES\tCHG001\t118.00\t\t"2,04,882.00"\n'
            "Disclaimer: This is a computer generated statement.\n"
        )
        rows, errors = parse_bank_statement_csv(tab_csv)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].txn_date, date(2026, 12, 5))
        self.assertEqual(rows[0].credit, Decimal("105000.00"))
        self.assertEqual(rows[0].balance, Decimal("205000.00"))
        self.assertEqual(rows[1].debit, Decimal("118.00"))
        self.assertEqual(detect_bank_csv_format(tab_csv), "sbi")

        comma_csv = """State Bank of India
Account No: 1234567890
Txn Date,Value Date,Description,Ref No./Cheque No.,Debit,Credit,Balance
5 Dec 2026,5 Dec 2026,NEFT CR-RAZORPAY,UTR001,,"1,05,000.00","2,05,000.00"
5 Dec 2026,5 Dec 2026,SBI BANK AMC CHARGES,CHG001,118.00,,"2,04,882.00"
"""
        c_rows, c_errors = parse_bank_statement_csv(comma_csv)
        self.assertEqual(c_errors, [])
        self.assertEqual(len(c_rows), 2)
        self.assertEqual(c_rows[0].credit, Decimal("105000.00"))

    def test_axis_bank_csv_timestamp_dates_opening_total_and_combined_drcr(self) -> None:
        separate_csv = """Axis Bank Statement
Account No: 918020012345678
Tran Date,CHQNO,PARTICULARS,DR,CR,BAL,SOL
01-12-2026,,OPENING BALANCE,,,100000.00,
05-12-2026 14:32:10,CHQ001,UPI TRANSFER TO VENDOR,5000.00,,95000.00,1234
06-12-2026 09:15:00,,AXIS BANK SMS CHARGES,118.00,,94882.00,1234
,,TRANSACTION TOTAL,5118.00,0.00,94882.00,
"""
        rows, errors = parse_bank_statement_csv(separate_csv)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].txn_date, date(2026, 12, 5))
        self.assertEqual(rows[0].utr, "CHQ001")
        self.assertEqual(rows[0].debit, Decimal("5000.00"))
        self.assertEqual(rows[1].debit, Decimal("118.00"))
        self.assertEqual(detect_bank_csv_format(separate_csv), "axis")

        combined_csv = """Axis Bank
Tran Date,PARTICULARS,AMOUNT,DR|CR,BAL,SOL
05-12-2026 14:32:10,UPI TRANSFER,5000.00,DR,95000.00,1234
06-12-2026,NEFT CR,2000.00,CR,97000.00,1234
"""
        c_rows, c_errors = parse_bank_statement_csv(combined_csv)
        self.assertEqual(c_errors, [])
        self.assertEqual(len(c_rows), 2)
        self.assertEqual(c_rows[0].debit, Decimal("5000.00"))
        self.assertEqual(c_rows[1].credit, Decimal("2000.00"))

    def test_kotakbank_csv_dual_drcr_od_balance_and_separate_format(self) -> None:
        dual_csv = """Kotak Mahindra Bank Ltd
Date,Narration,Chq/Ref No,Amount,Dr / Cr,Balance,Dr / Cr
05/12/2026,UPI DR-VENDOR,UTR001,5000.00,DR,15000.00,DR
06/12/2026,NEFT CR-SETTLEMENT,UTR002,10000.00,CR,5000.00,DR
07/12/2026,NEFT CR-SETTLEMENT,UTR003,10000.00,CR,5000.00,CR
"""
        rows, errors = parse_bank_statement_csv(dual_csv)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0].debit, Decimal("5000.00"))
        self.assertEqual(rows[0].balance, Decimal("-15000.00"))
        self.assertEqual(rows[1].credit, Decimal("10000.00"))
        self.assertEqual(rows[1].balance, Decimal("-5000.00"))
        self.assertEqual(rows[2].credit, Decimal("10000.00"))
        self.assertEqual(rows[2].balance, Decimal("5000.00"))
        self.assertEqual(detect_bank_csv_format(dual_csv), "kotak")

        separate_csv = """Kotak Mahindra Bank
Date,Description,Ref No,Debit,Credit,Balance
05/12/2026,UPI DR-SUPPLIER,UTR777,2000.00,,3000.00
06/12/2026,NEFT CR-PAYOUT,UTR778,,1000.00,4000.00
"""
        s_rows, s_errors = parse_bank_statement_csv(separate_csv)
        self.assertEqual(s_errors, [])
        self.assertEqual(len(s_rows), 2)
        self.assertEqual(s_rows[0].debit, Decimal("2000.00"))
        self.assertEqual(s_rows[1].credit, Decimal("1000.00"))

    def test_idfc_first_bank_csv_mmm_dates_preamble_and_footer(self) -> None:
        csv_text = """IDFC FIRST Bank Ltd
Account Statement
Transaction Date,Value Date,Narration,Reference No,Debit,Credit,Balance
05-Dec-2026,05-Dec-2026,NEFT CR-RAZORPAY,UTR001,,5000.00,55000.00
06-Dec-2026,06-Dec-2026,IDFC FIRST BANK AMC CHARGES,CHG001,118.00,,54882.00
Total Debit,118.00
Closing Balance,54882.00
End of Statement
"""
        rows, errors = parse_bank_statement_csv(csv_text)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].txn_date, date(2026, 12, 5))
        self.assertEqual(rows[0].credit, Decimal("5000.00"))
        self.assertEqual(rows[1].debit, Decimal("118.00"))
        self.assertEqual(detect_bank_csv_format(csv_text), "idfc_first")

    def test_cc_od_balance_sign_formats_and_contradictory_cr_balance(self) -> None:
        csv_text = """Date,Narration,Amount,Cr/Dr,Balance
05/12/2026,R1,1.00,CR,"-50,000.00"
05/12/2026,R2,1.00,CR,"(50,000.00)"
05/12/2026,R3,1.00,CR,"50,000.00 Dr"
05/12/2026,R4,1.00,CR,"40,000.00 Dr"
05/12/2026,R5,1.00,CR,"50,000.00 CR"
05/12/2026,R6,1.00,CR,"-50000.00 CR"
"""
        rows, errors = parse_bank_statement_csv(csv_text)
        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0].balance, Decimal("-50000.00"))
        self.assertEqual(rows[1].balance, Decimal("-50000.00"))
        self.assertEqual(rows[2].balance, Decimal("-50000.00"))
        self.assertEqual(rows[3].balance, Decimal("-40000.00"))
        self.assertEqual(rows[4].balance, Decimal("50000.00"))
        self.assertEqual(len(errors), 1)
        self.assertIn("contradictory negative Balance", errors[0])

    def test_negative_cc_od_reconciliation_flow_cross_zero_deeper_and_tamper(self) -> None:
        header = "txn_id,txn_date,narration,utr,debit,credit,balance\n"

        def reconcile_one(
            opening: str,
            closing: str,
            row_line: str,
            flow_kind: str = "razorpay_payout",
            direction: str = "credit",
        ) -> object:
            return reconcile_bank_statement(
                BankReconRequest(
                    brand_name="OD Brand",
                    bank_name="HDFC Bank",
                    rail=BankRailType.CSV_STATEMENT_UPLOAD,
                    opening_balance=Decimal(opening),
                    closing_balance=Decimal(closing),
                    statement_csv=header + row_line + "\n",
                    expected_flows=[
                        ExpectedBankFlow(
                            flow_id="FL-1",
                            flow_kind=flow_kind,
                            direction=direction,
                            utr="UTR-OD-1",
                            expected_amount=Decimal("10000.00")
                            if direction == "credit" and opening == "-50000.00"
                            else Decimal("35000.00")
                            if direction == "credit"
                            else Decimal("5000.00"),
                        )
                    ],
                )
            )

        od = reconcile_one(
            "-50000.00",
            "-40000.00",
            "T1,2026-12-05,RAZORPAY SETTLEMENT,UTR-OD-1,0.00,10000.00,-40000.00",
        )
        self.assertEqual(od.safe_end_state, SafeEndState.AUTO_VERIFIED)  # type: ignore[attr-defined]
        self.assertTrue(od.books_balanced)  # type: ignore[attr-defined]
        self.assertEqual(od.computed_closing_balance, Decimal("-40000.00"))  # type: ignore[attr-defined]
        _dr_cr_equal(self, od)

        crossing = reconcile_one(
            "-20000.00",
            "15000.00",
            "T2,2026-12-05,RAZORPAY SETTLEMENT,UTR-OD-1,0.00,35000.00,15000.00",
        )
        self.assertEqual(crossing.safe_end_state, SafeEndState.AUTO_VERIFIED)  # type: ignore[attr-defined]
        self.assertEqual(crossing.computed_closing_balance, Decimal("15000.00"))  # type: ignore[attr-defined]
        _dr_cr_equal(self, crossing)

        deeper = reconcile_one(
            "-10000.00",
            "-15000.00",
            "T3,2026-12-05,VENDOR PAYMENT,UTR-OD-1,5000.00,0.00,-15000.00",
            flow_kind="vendor_bill",
            direction="debit",
        )
        self.assertEqual(deeper.safe_end_state, SafeEndState.AUTO_VERIFIED)  # type: ignore[attr-defined]
        self.assertEqual(deeper.computed_closing_balance, Decimal("-15000.00"))  # type: ignore[attr-defined]

        parentheses = reconcile_one(
            "-50000.00",
            "-40000.00",
            'T4,2026-12-05,RAZORPAY SETTLEMENT,UTR-OD-1,0.00,10000.00,"(40,000.00)"',
        )
        self.assertEqual(parentheses.safe_end_state, SafeEndState.AUTO_VERIFIED)  # type: ignore[attr-defined]
        self.assertEqual(parentheses.computed_closing_balance, Decimal("-40000.00"))  # type: ignore[attr-defined]

        dr_tagged = reconcile_one(
            "-50000.00",
            "-40000.00",
            'T5,2026-12-05,RAZORPAY SETTLEMENT,UTR-OD-1,0.00,10000.00,"40,000.00 Dr"',
        )
        self.assertEqual(dr_tagged.safe_end_state, SafeEndState.AUTO_VERIFIED)  # type: ignore[attr-defined]
        self.assertEqual(dr_tagged.computed_closing_balance, Decimal("-40000.00"))  # type: ignore[attr-defined]

        tampered = reconcile_one(
            "-50000.00",
            "-40000.00",
            "T6,2026-12-05,RAZORPAY SETTLEMENT,UTR-OD-1,0.00,10000.00,-39000.00",
        )
        self.assertEqual(tampered.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)  # type: ignore[attr-defined]
        self.assertIn(
            "BANK_RUNNING_BALANCE_MISMATCH",
            {e.code for e in tampered.exceptions},  # type: ignore[attr-defined]
        )

    def test_upload_csv_negative_opening_e2e_and_nan_clean_422(self) -> None:
        hdfc_csv = """HDFC BANK LTD
Account No : 50200012345678
Statement From : 01/12/2026 To 31/12/2026
****************************************
Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance
05/12/26,HDFC BANK SMS CHARGES,CHG001,05/12/26,100.00,,-50100.00
"""
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "lemon_b1a_test.db")
            set_workspace_store(store)
            try:
                client = TestClient(app)
                r_ok = client.post(
                    "/api/v1/banking/upload-csv",
                    files={
                        "file": (
                            "hdfc_od.csv",
                            hdfc_csv.encode("utf-8-sig"),
                            "text/csv",
                        )
                    },
                    data={
                        "opening_balance": "-50000.00",
                        "brand_name": "OD Brand",
                        "bank_name": "HDFC Bank",
                    },
                )
                self.assertEqual(r_ok.status_code, 200)
                body = r_ok.json()
                self.assertEqual(body["safe_end_state"], "auto_verified")
                self.assertEqual(body["computed_closing_balance"], "-50100.00")
                self.assertTrue(body["books_balanced"])

                r_nan = client.post(
                    "/api/v1/banking/upload-csv",
                    files={
                        "file": (
                            "hdfc_od.csv",
                            hdfc_csv.encode("utf-8"),
                            "text/csv",
                        )
                    },
                    data={"opening_balance": "NaN", "brand_name": "OD Brand"},
                )
                self.assertEqual(r_nan.status_code, 422)
                self.assertIn("Opening balance", r_nan.json()["error"])
            finally:
                set_workspace_store(None)

    def test_gst_bank_charge_without_gstr2b_parks_unverified_itc_for_top6_banks(self) -> None:
        narrations = [
            "HDFC BANK SMS CHARGES INCL GST",
            "ICICI BANK NEFT CHARGES IGST",
            "STATE BANK OF INDIA SMS CHARGES INCL GST",
            "AXIS BANK AMC CHARGES IGST",
            "KOTAK MAHINDRA BANK SMS CHARGES CGST SGST",
            "IDFC FIRST BANK FOLIO CHARGES INCL GST",
        ]
        for narration in narrations:
            with self.subTest(narration=narration):
                res = reconcile_bank_statement(
                    BankReconRequest(
                        brand_name="Fee Brand",
                        rail=BankRailType.CSV_STATEMENT_UPLOAD,
                        opening_balance=Decimal("10000.00"),
                        closing_balance=Decimal("9882.00"),
                        rows=[
                            BankStatementRow(
                                txn_id="BC-1",
                                txn_date=date(2026, 12, 13),
                                narration=narration,
                                utr="CHG2026121305",
                                debit=Decimal("118.00"),
                                balance=Decimal("9882.00"),
                            )
                        ],
                    )
                )
                self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
                self.assertTrue(res.books_balanced)
                self.assertEqual(res.bank_fee_gst_itc_inr, Decimal("0.00"))
                self.assertEqual(res.bank_fee_unverified_gst_itc_inr, Decimal("18.00"))
                self.assertIn(
                    "BANK_CHARGE_ITC_PENDING_GSTR2B",
                    {e.code for e in res.exceptions},
                )
                tb = _tb_map(res)
                self.assertEqual(tb["Unverified_ITC_Pending_GSTR2B"].dr, Decimal("18.00"))  # type: ignore[attr-defined]
                self.assertNotIn("Input_GST_ITC_Services", tb)
                self.assertEqual(tb["Bank_Charges_Expense"].dr, Decimal("100.00"))  # type: ignore[attr-defined]
                self.assertEqual(tb["Bank_Account"].cr, Decimal("118.00"))  # type: ignore[attr-defined]
                line = res.lines[0]
                self.assertEqual(line.status, BankMatchStatus.BANK_CHARGES_UNVERIFIED_ITC)
                self.assertEqual(line.gst_itc_recovered, Decimal("0.00"))
                self.assertEqual(line.unverified_gst_itc, Decimal("18.00"))
                _dr_cr_equal(self, res)

        # Bank charge without GST mention: full expense, no GST split, no warning
        no_gst = reconcile_bank_statement(
            BankReconRequest(
                brand_name="Fee Brand",
                opening_balance=Decimal("1000.00"),
                closing_balance=Decimal("900.00"),
                rows=[
                    BankStatementRow(
                        txn_id="BC-2",
                        txn_date=date(2026, 12, 13),
                        narration="HDFC BANK SMS CHARGES",
                        debit=Decimal("100.00"),
                        balance=Decimal("900.00"),
                    )
                ],
            )
        )
        self.assertEqual(no_gst.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(no_gst.bank_fee_gst_itc_inr, Decimal("0.00"))
        self.assertEqual(no_gst.bank_fee_unverified_gst_itc_inr, Decimal("0.00"))
        self.assertEqual(no_gst.exceptions, ())
        tb = _tb_map(no_gst)
        self.assertEqual(tb["Bank_Charges_Expense"].dr, Decimal("100.00"))  # type: ignore[attr-defined]
        self.assertNotIn("Input_GST_ITC_Services", tb)
        self.assertNotIn("Unverified_ITC_Pending_GSTR2B", tb)

    def test_founder_bank_charges_classification_unverified_partial_and_consolidated_full(self) -> None:
        row = BankStatementRow(
            txn_id="T1",
            txn_date=date(2026, 12, 14),
            narration="UPI DR-9988776655-PERSONAL TRANSFER",
            utr="UPI2026121406",
            debit=Decimal("118.00"),
            balance=Decimal("9882.00"),
        )
        base_req = BankReconRequest(
            brand_name="Fee Brand",
            opening_balance=Decimal("10000.00"),
            closing_balance=Decimal("9882.00"),
            rows=[row],
            resolutions=[
                BankSuspenseResolution(
                    txn_id="T1",
                    classification="bank_charges",
                    note="Founder confirmed bank charges",
                )
            ],
        )
        unverified = reconcile_bank_statement(base_req)
        self.assertEqual(unverified.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(unverified.bank_fee_gst_itc_inr, Decimal("0.00"))
        self.assertEqual(unverified.bank_fee_unverified_gst_itc_inr, Decimal("18.00"))
        tb = _tb_map(unverified)
        self.assertEqual(tb["Unverified_ITC_Pending_GSTR2B"].dr, Decimal("18.00"))  # type: ignore[attr-defined]
        self.assertNotIn("Input_GST_ITC_Services", tb)
        self.assertEqual(
            unverified.lines[0].status, BankMatchStatus.BANK_CHARGES_UNVERIFIED_ITC
        )
        _dr_cr_equal(self, unverified)

        partial = reconcile_bank_statement(
            base_req.model_copy(
                update={
                    "bank_gstr2b_invoices": [
                        BankGstr2bInvoice(
                            invoice_no="HDFC/CONS/1226",
                            bank_gstin=HDFC_GSTIN,
                            gst_amount=Decimal("10.00"),
                        )
                    ]
                }
            )
        )
        self.assertEqual(partial.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(partial.bank_fee_gst_itc_inr, Decimal("10.00"))
        self.assertEqual(partial.bank_fee_unverified_gst_itc_inr, Decimal("8.00"))
        p_tb = _tb_map(partial)
        self.assertEqual(p_tb["Input_GST_ITC_Services"].dr, Decimal("10.00"))  # type: ignore[attr-defined]
        self.assertEqual(p_tb["Unverified_ITC_Pending_GSTR2B"].dr, Decimal("8.00"))  # type: ignore[attr-defined]
        pending_ex = [
            e for e in partial.exceptions if e.code == "BANK_CHARGE_ITC_PENDING_GSTR2B"
        ]
        self.assertEqual(len(pending_ex), 1)
        self.assertEqual(pending_ex[0].amount_diff, Decimal("8.00"))
        partial_note = partial.lines[0].plain_english_note
        self.assertIn("10.00 GSTR-2B verified ITC", partial_note)
        self.assertIn("HDFC/CONS/1226", partial_note)
        self.assertIn(
            "8.00 GST parked in Unverified ITC pending bank GSTR-2B invoice", partial_note
        )
        _dr_cr_equal(self, partial)

        consolidated_full = reconcile_bank_statement(
            base_req.model_copy(
                update={
                    "bank_gstr2b_invoices": [
                        BankGstr2bInvoice(
                            invoice_no="HDFC/CONS/1226",
                            bank_gstin=HDFC_GSTIN,
                            gst_amount=Decimal("18.00"),
                        )
                    ]
                }
            )
        )
        self.assertEqual(consolidated_full.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(consolidated_full.bank_fee_gst_itc_inr, Decimal("18.00"))
        self.assertEqual(consolidated_full.bank_fee_unverified_gst_itc_inr, Decimal("0.00"))
        c_tb = _tb_map(consolidated_full)
        self.assertEqual(c_tb["Input_GST_ITC_Services"].dr, Decimal("18.00"))  # type: ignore[attr-defined]
        self.assertNotIn("Unverified_ITC_Pending_GSTR2B", c_tb)
        self.assertEqual(
            consolidated_full.lines[0].status, BankMatchStatus.BANK_CHARGES_WITH_GST
        )
        self.assertIn("HDFC/CONS/1226", consolidated_full.lines[0].plain_english_note)

    def test_bank_charge_gst_exact_reference_invalid_gstin_and_pool_cap(self) -> None:
        row = BankStatementRow(
            txn_id="BC-REF",
            txn_date=date(2026, 12, 13),
            narration="HDFC BANK NEFT/SMS CHARGES INCL GST",
            utr="CHG2026121305",
            debit=Decimal("118.00"),
            balance=Decimal("9882.00"),
        )
        exact = reconcile_bank_statement(
            BankReconRequest(
                brand_name="Fee Brand",
                opening_balance=Decimal("10000.00"),
                closing_balance=Decimal("9882.00"),
                rows=[row],
                bank_gstr2b_invoices=[
                    BankGstr2bInvoice(
                        invoice_no="HDFC/MH/2627/120089",
                        bank_gstin=HDFC_GSTIN,
                        taxable_value=Decimal("100.00"),
                        gst_amount=Decimal("18.00"),
                        reference="CHG2026121305",
                    )
                ],
            )
        )
        self.assertEqual(exact.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(exact.bank_fee_gst_itc_inr, Decimal("18.00"))
        self.assertEqual(exact.bank_fee_unverified_gst_itc_inr, Decimal("0.00"))
        self.assertEqual(exact.lines[0].status, BankMatchStatus.BANK_CHARGES_WITH_GST)
        self.assertEqual(exact.lines[0].gst_itc_recovered, Decimal("18.00"))
        self.assertIn("HDFC/MH/2627/120089", exact.lines[0].plain_english_note)
        _dr_cr_equal(self, exact)

        invalid_gstin = reconcile_bank_statement(
            BankReconRequest(
                opening_balance=Decimal("10000.00"),
                rows=[row],
                bank_gstr2b_invoices=[
                    BankGstr2bInvoice(
                        invoice_no="HDFC/MH/2627/BAD",
                        bank_gstin="INVALIDGSTIN123",
                        gst_amount=Decimal("18.00"),
                    )
                ],
            )
        )
        self.assertEqual(invalid_gstin.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn(
            "INVALID_BANK_GSTR2B_INVOICE",
            {e.code for e in invalid_gstin.exceptions},
        )

        duplicate = reconcile_bank_statement(
            BankReconRequest(
                opening_balance=Decimal("10000.00"),
                rows=[row],
                bank_gstr2b_invoices=[
                    BankGstr2bInvoice(
                        invoice_no="HDFC/MH/2627/DUP",
                        bank_gstin=HDFC_GSTIN,
                        gst_amount=Decimal("9.00"),
                    ),
                    BankGstr2bInvoice(
                        invoice_no=" hdfc/mh/2627/dup ",
                        bank_gstin=HDFC_GSTIN,
                        gst_amount=Decimal("9.00"),
                    ),
                ],
            )
        )
        self.assertEqual(duplicate.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn(
            "DUPLICATE_BANK_GSTR2B_INVOICE",
            {e.code for e in duplicate.exceptions},
        )

        # Consolidated pool cannot be over-claimed across two charge rows.
        pooled = reconcile_bank_statement(
            BankReconRequest(
                brand_name="Fee Brand",
                opening_balance=Decimal("10000.00"),
                closing_balance=Decimal("9764.00"),
                rows=[
                    BankStatementRow(
                        txn_id="BC-1",
                        txn_date=date(2026, 12, 13),
                        narration="HDFC BANK SMS CHARGES INCL GST",
                        debit=Decimal("118.00"),
                        balance=Decimal("9882.00"),
                    ),
                    BankStatementRow(
                        txn_id="BC-2",
                        txn_date=date(2026, 12, 14),
                        narration="HDFC BANK SMS CHARGES INCL GST",
                        debit=Decimal("118.00"),
                        balance=Decimal("9764.00"),
                    ),
                ],
                bank_gstr2b_invoices=[
                    BankGstr2bInvoice(
                        invoice_no="HDFC/CONS/1226",
                        bank_gstin=HDFC_GSTIN,
                        gst_amount=Decimal("18.00"),
                    )
                ],
            )
        )
        self.assertEqual(pooled.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(pooled.bank_fee_gst_itc_inr, Decimal("18.00"))
        self.assertEqual(pooled.bank_fee_unverified_gst_itc_inr, Decimal("18.00"))
        p_tb = _tb_map(pooled)
        self.assertEqual(p_tb["Input_GST_ITC_Services"].dr, Decimal("18.00"))  # type: ignore[attr-defined]
        self.assertEqual(p_tb["Unverified_ITC_Pending_GSTR2B"].dr, Decimal("18.00"))  # type: ignore[attr-defined]
        self.assertEqual(
            [ln.status for ln in pooled.lines],
            [
                BankMatchStatus.BANK_CHARGES_WITH_GST,
                BankMatchStatus.BANK_CHARGES_UNVERIFIED_ITC,
            ],
        )
        _dr_cr_equal(self, pooled)

    def test_disabled_live_banking_stub_client_engine_and_rest(self) -> None:
        self.assertIs(LIVE_BANKING_FEED_ENABLED, False)

        bad_targets = [
            "https://api.sahamati-aa.org.in",
            "https://127.0.0.1",
            "https://evil.example.com",
            "http://api.decentro.tech",
        ]
        for target in bad_targets:
            with self.subTest(target=target):
                mode, _, exs = BankingFeedClient(base_url=target).fetch_statement_or_simulate(
                    account_masked="XXXX4821", execute_live=True
                )
                self.assertEqual(mode, "blocked")
                self.assertEqual(exs[0].code, "INVALID_BANKING_PROVIDER_HOST")
                self.assertEqual(exs[0].severity, SafeEndState.HARD_INTEGRITY_BLOCK)

        ok_client = BankingFeedClient(base_url="https://api.decentro.tech", offline_mode=False)
        self.assertIs(ok_client.is_live_configured, False)
        mode, host, exs = ok_client.fetch_statement_or_simulate(
            account_masked="XXXX4821", execute_live=True
        )
        self.assertEqual(mode, "disabled")
        self.assertEqual(host, "api.decentro.tech")
        self.assertNotIn(mode, {"live_corporate_banking", "offline_corporate_banking_sandbox"})
        self.assertEqual(exs[0].code, "LIVE_BANKING_SYNC_DISABLED")
        self.assertEqual(exs[0].severity, SafeEndState.HARD_INTEGRITY_BLOCK)

        csv_text = (
            "txn_id,txn_date,narration,utr,debit,credit,balance\n"
            "T1,2026-12-05,UPI DEPOSIT,UTR1,0.00,100.00,10100.00\n"
        )
        webhook_res = reconcile_bank_statement(
            BankReconRequest(
                rail=BankRailType.CORPORATE_CONNECTED_BANKING_WEBHOOK,
                opening_balance=Decimal("10000.00"),
                statement_csv=csv_text,
            )
        )
        self.assertEqual(webhook_res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertEqual(webhook_res.banking_mode, "disabled")
        self.assertIn("LIVE_BANKING_SYNC_DISABLED", {e.code for e in webhook_res.exceptions})

        exec_res = reconcile_bank_statement(
            BankReconRequest(
                rail=BankRailType.CSV_STATEMENT_UPLOAD,
                execute_live=True,
                opening_balance=Decimal("10000.00"),
                statement_csv=csv_text,
            )
        )
        self.assertEqual(exec_res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("LIVE_BANKING_SYNC_DISABLED", {e.code for e in exec_res.exceptions})

        with tempfile.TemporaryDirectory() as tmp:
            store = WorkspaceStore(Path(tmp) / "lemon_b1a_live.db")
            set_workspace_store(store)
            try:
                client = TestClient(app)
                base_payload = {
                    "brand_name": "Live Block Brand",
                    "opening_balance": "10000.00",
                    "statement_csv": csv_text,
                    "persist_audit": False,
                }
                r_webhook = client.post(
                    "/api/v1/banking/reconcile",
                    json={
                        **base_payload,
                        "rail": "corporate_connected_banking_webhook",
                        "execute_live": True,
                    },
                )
                self.assertEqual(r_webhook.status_code, 422)
                w_res = r_webhook.json()["result"]
                self.assertEqual(w_res["safe_end_state"], "hard_integrity_block")
                self.assertEqual(w_res["banking_mode"], "disabled")
                self.assertIn(
                    "LIVE_BANKING_SYNC_DISABLED",
                    {e["code"] for e in w_res["exceptions"]},
                )

                r_exec = client.post(
                    "/api/v1/banking/reconcile",
                    json={
                        **base_payload,
                        "rail": "csv_statement_upload",
                        "execute_live": True,
                    },
                )
                self.assertEqual(r_exec.status_code, 422)
                e_res = r_exec.json()["result"]
                self.assertEqual(e_res["safe_end_state"], "hard_integrity_block")
                self.assertIn(
                    "LIVE_BANKING_SYNC_DISABLED",
                    {e["code"] for e in e_res["exceptions"]},
                )
            finally:
                set_workspace_store(None)

    def test_corrupt_csv_fail_closed_cases(self) -> None:
        bad_date = (
            "Date,Narration,Debit,Credit,Balance\n"
            "05/12/2026,VALID UPI,100.00,,900.00\n"
            "99/99/2026,BAD DATE ROW,50.00,,850.00\n"
        )
        rows, errors = parse_bank_statement_csv(bad_date)
        self.assertEqual(len(rows), 1)
        self.assertTrue(errors)
        res_date = reconcile_bank_statement(
            BankReconRequest(
                opening_balance=Decimal("1000.00"),
                closing_balance=Decimal("850.00"),
                statement_csv=bad_date,
            )
        )
        self.assertEqual(res_date.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("BANK_CSV_PARSE_ERROR", {e.code for e in res_date.exceptions})

        bad_amount = (
            "Date,Narration,Debit,Credit,Balance\n"
            "05/12/2026,VALID UPI,100.00,,900.00\n"
            "06/12/2026,BAD AMOUNT,ABC,,850.00\n"
        )
        _, amount_errors = parse_bank_statement_csv(bad_amount)
        self.assertTrue(amount_errors)
        res_amount = reconcile_bank_statement(
            BankReconRequest(
                opening_balance=Decimal("1000.00"),
                closing_balance=Decimal("850.00"),
                statement_csv=bad_amount,
            )
        )
        self.assertEqual(res_amount.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("BANK_CSV_PARSE_ERROR", {e.code for e in res_amount.exceptions})

        contradictory = (
            "Date,Narration,Debit,Credit,Balance\n"
            '05/12/2026,UPI DR,100.00,,"-50000.00 CR"\n'
        )
        _, contra_errors = parse_bank_statement_csv(contradictory)
        self.assertTrue(contra_errors)
        res_contra = reconcile_bank_statement(
            BankReconRequest(
                opening_balance=Decimal("1000.00"),
                statement_csv=contradictory,
            )
        )
        self.assertEqual(res_contra.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("BANK_CSV_PARSE_ERROR", {e.code for e in res_contra.exceptions})

        no_header = "foo,bar,baz\n1,2,3\n"
        zero_rows, zero_errors = parse_bank_statement_csv(no_header)
        self.assertEqual(zero_rows, [])
        self.assertTrue(any("Could not detect a valid bank statement header row" in e for e in zero_errors))
        res_no_header = reconcile_bank_statement(
            BankReconRequest(opening_balance=Decimal("0.00"), statement_csv=no_header)
        )
        self.assertEqual(res_no_header.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("BANK_CSV_PARSE_ERROR", {e.code for e in res_no_header.exceptions})
        self.assertEqual(detect_bank_csv_format(""), "unknown")
        self.assertEqual(detect_bank_csv_format(no_header), "unknown")


    def test_corrupt_bad_date_total_vendor_row_not_dropped(self) -> None:
        csv_text = (
            "Date,Narration,Debit,Credit,Balance\n"
            "05/12/2026,VALID UPI,100.00,,900.00\n"
            "99/99/2026,NEFT DR-TOTAL LOGISTICS PVT LTD,50.00,,850.00\n"
            "07/12/2026,NEXT VALID ROW,10.00,,840.00\n"
        )
        rows, errors = parse_bank_statement_csv(csv_text)
        self.assertEqual(len(rows), 2)
        self.assertEqual([r.narration for r in rows], ["VALID UPI", "NEXT VALID ROW"])
        self.assertEqual(len(errors), 1)
        self.assertIn("invalid or missing transaction date", errors[0])
        self.assertIn("99/99/2026", errors[0])

        res = reconcile_bank_statement(
            BankReconRequest(
                opening_balance=Decimal("1000.00"),
                closing_balance=Decimal("840.00"),
                statement_csv=csv_text,
            )
        )
        self.assertEqual(res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("BANK_CSV_PARSE_ERROR", {e.code for e in res.exceptions})

    def test_dated_transaction_total_summary_row_skipped(self) -> None:
        csv_text = """Axis Bank
Tran Date,CHQNO,PARTICULARS,DR,CR,BAL,SOL
05-12-2026,CHQ001,UPI TRANSFER,5000.00,,95000.00,1234
31-12-2026,,TRANSACTION TOTAL,5118.00,5000.00,99882.00,
"""
        rows, errors = parse_bank_statement_csv(csv_text)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].narration, "UPI TRANSFER")
        self.assertEqual(rows[0].debit, Decimal("5000.00"))

    def test_dual_drcr_header_without_preamble_detects_kotak(self) -> None:
        csv_text = """Date,Narration,Chq/Ref No,Amount,Dr / Cr,Balance,Dr / Cr
05/12/2026,UPI DR-VENDOR,UTR001,5000.00,DR,15000.00,DR
06/12/2026,NEFT CR-SETTLEMENT,UTR002,10000.00,CR,5000.00,DR
"""
        rows, errors = parse_bank_statement_csv(csv_text)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 2)
        self.assertEqual(detect_bank_csv_format(csv_text), "kotak")
        self.assertEqual(rows[0].balance, Decimal("-15000.00"))
        self.assertEqual(rows[1].balance, Decimal("-5000.00"))

    def test_combined_amount_blank_drcr_uses_inline_tag(self) -> None:
        csv_text = """Date,Narration,Reference,Amount,Dr / Cr,Balance
05/12/2026,NEFT CR-RAZORPAY,UTR001,"500.00 Cr",,1000.00
06/12/2026,UPI DR-VENDOR,UTR002,200.00 Dr,,800.00
"""
        rows, errors = parse_bank_statement_csv(csv_text)
        self.assertEqual(errors, [])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].debit, Decimal("0.00"))
        self.assertEqual(rows[0].credit, Decimal("500.00"))
        self.assertEqual(rows[1].debit, Decimal("200.00"))
        self.assertEqual(rows[1].credit, Decimal("0.00"))

    def test_vendor_narrations_with_fee_substrings_stay_in_suspense(self) -> None:
        for narration in (
            "NEFT DR-AXIS COFFEE ROASTERS",
            "NEFT DR-HDFC BAMBOO PACKAGING",
        ):
            with self.subTest(narration=narration):
                res = reconcile_bank_statement(
                    BankReconRequest(
                        brand_name="Vendor Brand",
                        opening_balance=Decimal("10000.00"),
                        rows=[
                            BankStatementRow(
                                txn_id="V1",
                                txn_date=date(2026, 12, 5),
                                narration=narration,
                                debit=Decimal("500.00"),
                            )
                        ],
                    )
                )
                self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
                self.assertEqual(res.lines[0].status, BankMatchStatus.UNMATCHED_SUSPENSE)
                self.assertEqual(res.lines[0].ledger_account, "Bank_Suspense_Unclassified")
                self.assertIn("UNMATCHED_BANK_DEBIT", {e.code for e in res.exceptions})
                self.assertNotIn(
                    "BANK_CHARGE_ITC_PENDING_GSTR2B",
                    {e.code for e in res.exceptions},
                )
                self.assertNotIn("Bank_Charges_Expense", _tb_map(res))

    def test_reference_pinned_gstr2b_does_not_match_invoice_no_txn_id(self) -> None:
        res = reconcile_bank_statement(
            BankReconRequest(
                brand_name="Fee Brand",
                opening_balance=Decimal("10000.00"),
                closing_balance=Decimal("9882.00"),
                rows=[
                    BankStatementRow(
                        txn_id="1",
                        txn_date=date(2026, 12, 13),
                        narration="HDFC BANK SMS CHARGES INCL GST",
                        utr="UTR-ROW-1",
                        debit=Decimal("118.00"),
                        balance=Decimal("9882.00"),
                    )
                ],
                bank_gstr2b_invoices=[
                    BankGstr2bInvoice(
                        invoice_no="1",
                        bank_gstin=HDFC_GSTIN,
                        gst_amount=Decimal("18.00"),
                        reference="CHG-OTHER",
                    )
                ],
            )
        )
        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(res.bank_fee_gst_itc_inr, Decimal("0.00"))
        self.assertEqual(res.bank_fee_unverified_gst_itc_inr, Decimal("18.00"))
        tb = _tb_map(res)
        self.assertEqual(tb["Unverified_ITC_Pending_GSTR2B"].dr, Decimal("18.00"))  # type: ignore[attr-defined]
        self.assertNotIn("Input_GST_ITC_Services", tb)
        self.assertEqual(res.lines[0].status, BankMatchStatus.BANK_CHARGES_UNVERIFIED_ITC)

    def test_partial_gstr2b_auto_charge_note_mentions_both_amounts(self) -> None:
        res = reconcile_bank_statement(
            BankReconRequest(
                brand_name="Fee Brand",
                opening_balance=Decimal("10000.00"),
                closing_balance=Decimal("9882.00"),
                rows=[
                    BankStatementRow(
                        txn_id="BC-1",
                        txn_date=date(2026, 12, 13),
                        narration="HDFC BANK SMS CHARGES INCL GST",
                        debit=Decimal("118.00"),
                        balance=Decimal("9882.00"),
                    )
                ],
                bank_gstr2b_invoices=[
                    BankGstr2bInvoice(
                        invoice_no="HDFC/CONS/1226",
                        bank_gstin=HDFC_GSTIN,
                        gst_amount=Decimal("10.00"),
                    )
                ],
            )
        )
        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(res.bank_fee_gst_itc_inr, Decimal("10.00"))
        self.assertEqual(res.bank_fee_unverified_gst_itc_inr, Decimal("8.00"))
        note = res.lines[0].plain_english_note
        self.assertIn("10.00 GSTR-2B verified ITC", note)
        self.assertIn("HDFC/CONS/1226", note)
        self.assertIn(
            "8.00 GST parked in Unverified ITC pending bank GSTR-2B invoice", note
        )


if __name__ == "__main__":
    unittest.main()
