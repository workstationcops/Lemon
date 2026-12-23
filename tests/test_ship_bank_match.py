"""Ship-readiness tests: an uploaded bank statement finds the payouts and bills Lemon already knows."""

from __future__ import annotations

import csv
import io
import tempfile
import time
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.bank_expected import expected_bank_flows
from src.engine.bank_match import assign_flows
from src.engine.bank_recon import reconcile_bank_statement
from src.schema import (
    BankMatchStatus,
    BankReconRequest,
    BankReconResult,
    BankStatementRow,
    ExpectedBankFlow,
    ExpenseCategory,
    MarketplacePayout,
    PurchaseBillDraft,
    PurchaseBillResult,
    PurchaseBillSource,
    RazorpaySettlement,
    SafeEndState,
    ShipmentStatus,
    ShiprocketShipment,
    StoredPurchaseBill,
)
from tests.ship_builders import payment, razorpay_csv, shipment, shiprocket_csv

D = Decimal
SAMPLE_STATEMENT = (
    Path(__file__).resolve().parents[1]
    / "datasets"
    / "sample_banking"
    / "hdfc_dec_2026_statement.csv"
)
BRAND_GSTIN = "27AABCL1234C1Z4"
FEE_GST_SENTENCE = (
    "₹18.00 GST on bank fees can be claimed once the bank's invoice shows in your GST credit file."
)


def _day(number: int, month: int = 12, year: int = 2026) -> date:
    return date(year, month, number)


def _settlement(
    entity: str, net: str, utr: str, on: date | None = date(2026, 12, 8)
) -> RazorpaySettlement:
    return RazorpaySettlement(
        entity_id=entity,
        order_id=entity,
        net_credit=D(net),
        settlement_utr=utr,
        settlement_date=on,
    )


def _parcel(order: str, remitted: str, utr: str, on: date | None) -> ShiprocketShipment:
    return ShiprocketShipment(
        order_id=order,
        awb=f"AWB{order}",
        status=ShipmentStatus.DELIVERED,
        cod_remitted_amount=D(remitted),
        remittance_utr=utr,
        remittance_date=on,
    )


def _bill(
    bill_id: str,
    vendor: str,
    total: str,
    on: date | None,
    *,
    invoice_no: str = "",
    currency: str = "INR",
    usd: str = "0.00",
    state: SafeEndState = SafeEndState.AUTO_VERIFIED,
) -> StoredPurchaseBill:
    result = PurchaseBillResult(
        bill_id=bill_id,
        safe_end_state=state,
        posted_to_ledger=True,
        founder_approved=True,
        source=PurchaseBillSource.TEXT_PASTE,
        filename=f"{bill_id}.txt",
        extractor_mode="test",
        confidence=D("1.00"),
        vendor_name=vendor,
        vendor_gstin="27AABCP3322K1ZI",
        vendor_gstin_valid=True,
        invoice_no=invoice_no or bill_id,
        invoice_date=on,
        category=ExpenseCategory.OTHER_OVERHEAD,
        currency=currency,
        usd_amount=D(usd),
        fx_rate=D("85.00"),
        total_amount=D(total),
    )
    return StoredPurchaseBill(bill_id=bill_id, draft=PurchaseBillDraft(bill_id=bill_id), result=result)


def _row(
    txn: str,
    on: date,
    narration: str,
    *,
    utr: str = "",
    money_in: str = "0.00",
    money_out: str = "0.00",
) -> BankStatementRow:
    return BankStatementRow(
        txn_id=txn,
        txn_date=on,
        narration=narration,
        utr=utr,
        credit=D(money_in),
        debit=D(money_out),
    )


def _flows(**kwargs: object) -> tuple[ExpectedBankFlow, ...]:
    kwargs.setdefault("first_day", _day(1))
    kwargs.setdefault("last_day", _day(31))
    return expected_bank_flows(**kwargs)  # type: ignore[arg-type]


def _recon(
    rows: list[BankStatementRow], flows: tuple[ExpectedBankFlow, ...] | list[ExpectedBankFlow]
) -> BankReconResult:
    return reconcile_bank_statement(
        BankReconRequest(opening_balance=D("0.00"), rows=rows, expected_flows=list(flows))
    )


def _status(result: BankReconResult, txn: str) -> BankMatchStatus:
    return next(line.status for line in result.lines if line.txn_id == txn)


def _narrations(result: BankReconResult, code: str) -> list[str]:
    return [ex.narration for ex in result.exceptions if ex.code == code]


def _statement(rows: list[tuple[str, str, str, str, str]], opening: str = "100000.00") -> str:
    """rows: (date, narration, reference, money out, money in). Balances are worked out."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(["Txn ID", "Txn Date", "Narration", "UTR", "Debit", "Credit", "Balance"])
    balance = D(opening)
    for number, (on, narration, reference, out, money_in) in enumerate(rows, start=1):
        balance += D(money_in or "0") - D(out or "0")
        writer.writerow(
            [f"T{number:02d}", on, narration, reference, out, money_in, f"{balance:.2f}"]
        )
    return buffer.getvalue()


class TestExpectedFlows(unittest.TestCase):
    def test_two_payments_in_one_payout_are_summed_and_a_refund_lowers_it(self) -> None:
        flows = _flows(
            settlements=[
                _settlement("pay_1", "1000.00", " hdfcr52026120801 "),
                _settlement("pay_2", "1100.00", "HDFCR52026120801", _day(9)),
                _settlement("rfnd_1", "-250.00", "HDFCR52026120801"),
                _settlement("pay_3", "500.00", ""),
                _settlement("pay_4", "100.00", "UTRZERO0001"),
                _settlement("rfnd_2", "-100.00", "UTRZERO0001"),
            ]
        )
        self.assertEqual(len(flows), 1)
        flow = flows[0]
        self.assertEqual(flow.flow_id, "razorpay:HDFCR52026120801")
        self.assertEqual(flow.flow_kind, "razorpay_payout")
        self.assertEqual(flow.direction, "credit")
        self.assertEqual(flow.utr, "HDFCR52026120801")
        self.assertEqual(flow.reference, "HDFCR52026120801")
        self.assertEqual(flow.party_name, "Razorpay")
        self.assertEqual(flow.party_keywords, ("RAZORPAY",))
        self.assertEqual(flow.expected_amount, D("1850.00"))
        self.assertEqual(flow.expected_date, _day(9))

    def test_courier_payout_groups_parcels(self) -> None:
        flows = _flows(
            shipments=[
                _parcel("1", "1499.00", "SRUTR0000001", _day(10)),
                _parcel("2", "2499.00", "srutr0000001", _day(11)),
                _parcel("3", "0.00", "", None),
            ]
        )
        self.assertEqual(len(flows), 1)
        self.assertEqual(flows[0].flow_id, "cod:SRUTR0000001")
        self.assertEqual(flows[0].flow_kind, "cod_remittance")
        self.assertEqual(flows[0].party_name, "Shiprocket COD")
        self.assertEqual(flows[0].party_keywords, ("SHIPROCKET", "BIGFOOT"))
        self.assertEqual(flows[0].expected_amount, D("3998.00"))
        self.assertEqual(flows[0].expected_date, _day(11))

    def test_marketplace_payout_flow(self) -> None:
        flows = _flows(
            marketplace_payouts=[
                MarketplacePayout(
                    channel="amazon_in", reference="11500000001", paid_on=_day(9), amount=D("1045.00")
                ),
                MarketplacePayout(
                    channel="flipkart", reference="N-1", paid_on=_day(9), amount=D("900.00")
                ),
            ]
        )
        by_id = {flow.flow_id: flow for flow in flows}
        amazon = by_id["amazon_in:11500000001"]
        self.assertEqual(amazon.flow_kind, "marketplace_payout")
        self.assertEqual(amazon.party_name, "Amazon")
        self.assertEqual(amazon.party_keywords, ("AMAZON",))
        self.assertEqual(amazon.utr, "11500000001")
        flipkart = by_id["flipkart:N-1"]
        self.assertEqual(flipkart.party_name, "Flipkart")
        self.assertEqual(flipkart.utr, "")
        self.assertEqual(flipkart.reference, "N-1")

    def test_bills_window_currency_and_blocked_bills(self) -> None:
        flows = _flows(
            first_day=_day(5),
            last_day=_day(14),
            bills=[
                _bill("B-OK", "Loom Works Pvt Ltd", "11800.00", _day(6), invoice_no="LW-8"),
                _bill("B-OLD", "Loom Works", "100.00", _day(13, 12, 2025)),
                _bill("B-LATE", "Loom Works", "100.00", _day(14, 1, 2027)),
                _bill("B-ADVANCE", "Loom Works", "100.00", _day(13, 1, 2027)),
                _bill("B-NODATE", "Loom Works", "100.00", None),
                _bill("B-USD", "Shopify Inc", "39.00", _day(6), currency="USD"),
                _bill("B-BAD", "Loom Works", "100.00", _day(6), state=SafeEndState.HARD_INTEGRITY_BLOCK),
                _bill("B-ZERO", "Loom Works", "0.00", _day(6)),
                # A foreign bill whose total is already in rupees (39 x 85) is kept.
                _bill("B-FX", "Shopify Inc", "3315.00", _day(6), currency="USD", usd="39.00"),
            ],
        )
        self.assertEqual(
            sorted(flow.flow_id for flow in flows),
            ["bill:B-ADVANCE", "bill:B-FX", "bill:B-NODATE", "bill:B-OK"],
        )
        ok = next(flow for flow in flows if flow.flow_id == "bill:B-OK")
        self.assertEqual(ok.direction, "debit")
        self.assertEqual(ok.flow_kind, "vendor_bill")
        self.assertEqual(ok.reference, "LW-8")
        self.assertEqual(ok.party_name, "Loom Works Pvt Ltd")
        self.assertEqual(ok.expected_amount, D("11800.00"))
        self.assertEqual(ok.expected_date, _day(6))
        self.assertEqual(ok.utr, "")
        self.assertFalse(ok.must_appear)

    def test_payout_window_and_must_appear(self) -> None:
        dates = {
            "BEFOREWINDOW1": _day(24, 11),
            "WINDOWEDGE001": _day(25, 11),
            "FIRSTDAY00001": _day(5),
            "LASTMUST00001": _day(11),
            "TOORECENT0001": _day(12),
            "AFTEREND00001": _day(15),
            "NODATE0000001": None,
        }
        flows = _flows(
            first_day=_day(5),
            last_day=_day(14),
            settlements=[_settlement(f"pay_{utr}", "10.00", utr, on) for utr, on in dates.items()],
        )
        self.assertEqual(
            {flow.reference: flow.must_appear for flow in flows},
            {
                "WINDOWEDGE001": False,
                "FIRSTDAY00001": True,
                "LASTMUST00001": True,
                "TOORECENT0001": False,
            },
        )

    def test_long_and_odd_ids_are_short_unique_and_never_crash(self) -> None:
        long_utr = "X" * 200
        flows = _flows(
            settlements=[
                _settlement("pay_a", "10.00", long_utr + "A"),
                _settlement("pay_b", "11.00", long_utr + "B"),
                _settlement("pay_c", "12.00", "odd \x00 ; ref"),
            ],
            bills=[_bill("B" * 90, "", "5.00", None, invoice_no="")],
        )
        ids = [flow.flow_id for flow in flows]
        self.assertEqual(len(ids), 4)
        self.assertEqual(len(set(ids)), 4)
        self.assertTrue(all(len(flow_id) <= 64 for flow_id in ids))

    def test_at_most_2000_flows_payouts_first_then_newest_bills(self) -> None:
        bills = [
            _bill(f"B{number:05d}", "Loom Works", "5.00", _day(1) - timedelta(days=number % 300))
            for number in range(2500)
        ]
        flows = _flows(
            settlements=[_settlement("pay_1", "10.00", "UTR000000001", _day(2))], bills=bills
        )
        self.assertEqual(len(flows), 2000)
        self.assertEqual(flows[0].flow_id, "razorpay:UTR000000001")
        dates = [flow.expected_date for flow in flows[1:]]
        self.assertEqual(dates, sorted(dates, reverse=True))

    def test_20000_settlements_are_fast(self) -> None:
        rows = [
            _settlement(f"pay_{number}", "10.00", f"UTR{number // 40:08d}") for number in range(20000)
        ]
        started = time.process_time()
        flows = _flows(settlements=rows)
        self.assertLess(time.process_time() - started, 1.0)
        self.assertEqual(len(flows), 500)


class TestMatching(unittest.TestCase):
    def test_bill_found_by_invoice_number(self) -> None:
        flows = _flows(bills=[_bill("B1", "Surat Looms", "84000.00", _day(3), invoice_no="SL/2627/1104")])
        rows = [_row("T1", _day(6), "NEFT DR-SOMEONE-SL/2627/1104", utr="N1", money_out="84000.00")]
        match = assign_flows(rows, flows)[0]
        self.assertEqual((match.flow.flow_id, match.amount_exact, match.how), ("bill:B1", True, "reference"))

    def test_short_or_wordless_invoice_number_does_not_match_alone(self) -> None:
        flows = _flows(
            bills=[
                _bill("B1", "Loom Works", "500.00", _day(3), invoice_no="12"),
                _bill("B2", "Loom Works", "700.00", _day(3), invoice_no="INVOICE"),
            ]
        )
        rows = [
            _row("T1", _day(6), "UPI DR-STRANGER 12", money_out="500.00"),
            _row("T2", _day(6), "UPI DR-STRANGER INVOICE", money_out="700.00"),
        ]
        self.assertEqual(assign_flows(rows, flows), {})

    def test_bill_found_by_cut_off_name(self) -> None:
        flows = _flows(bills=[_bill("B1", "M/S Loom Works Pvt. Ltd.", "11800.00", _day(6), invoice_no="LW-8")])
        rows = [_row("T1", _day(12), "NEFT DR-LOOM WOR", utr="N345261234567", money_out="11800.00")]
        match = assign_flows(rows, flows)[0]
        self.assertEqual((match.flow.flow_id, match.how), ("bill:B1", "name"))
        joined = [_row("T1", _day(12), "UPI-LOOMWORKS-PAY", money_out="11800.00")]
        self.assertEqual(assign_flows(joined, flows)[0].flow.flow_id, "bill:B1")
        result = _recon(rows, flows)
        self.assertEqual(_status(result, "T1"), BankMatchStatus.MATCHED_VENDOR_BILL)
        self.assertIn("Matched by name, amount and date.", result.lines[0].plain_english_note)

    def test_filler_words_in_the_bank_line_do_not_break_the_name(self) -> None:
        flows = _flows(
            bills=[_bill("B1", "Facebook India Online Services Pvt. Ltd.", "295.00", _day(6), invoice_no="F1")]
        )
        rows = [_row("T1", _day(9), "CARD DR-FACEBOOK INDIA ONLINE", money_out="295.00")]
        self.assertEqual(assign_flows(rows, flows)[0].flow.flow_id, "bill:B1")

    def test_other_names_are_not_matched(self) -> None:
        flows = _flows(
            bills=[
                _bill("B1", "Loom Works Pvt Ltd", "11800.00", _day(6), invoice_no="LW-8"),
                _bill("B2", "Tata Pvt Ltd", "900.00", _day(6), invoice_no="TT-1"),
                _bill("B3", "Om Co", "700.00", _day(6), invoice_no="OM-1"),
            ]
        )
        rows = [
            _row("T1", _day(12), "NEFT DR-SHREE TRADERS", money_out="11800.00"),
            _row("T2", _day(12), "NEFT DR-LOOM HOUSE", money_out="11800.00"),
            _row("T3", _day(12), "NEFT DR-LOOM WO", money_out="11800.00"),
            _row("T4", _day(12), "UPI DR-TATA", money_out="900.00"),
            _row("T5", _day(12), "UPI DR-OM", money_out="700.00"),
        ]
        self.assertEqual(assign_flows(rows, flows), {})

    def test_two_parties_that_both_fit_match_nothing(self) -> None:
        flows = _flows(
            bills=[
                _bill("B1", "Loom Works", "500.00", _day(6), invoice_no="AAAA1"),
                _bill("B2", "Surat Traders", "500.00", _day(6), invoice_no="BBBB2"),
            ]
        )
        rows = [_row("T1", _day(8), "NEFT DR-LOOM WORKS FOR SURAT TRADERS", money_out="500.00")]
        self.assertEqual(assign_flows(rows, flows), {})

    def test_two_bills_of_one_supplier_take_the_nearest_date(self) -> None:
        flows = _flows(
            last_day=_day(31),
            first_day=_day(1, 11),
            bills=[
                _bill("NOV", "Loom Works", "500.00", _day(1, 11), invoice_no="LW-NOV"),
                _bill("DEC", "Loom Works", "500.00", _day(1), invoice_no="LW-DEC"),
            ],
        )
        rows = [
            _row("T1", _day(3, 11), "NEFT DR-LOOM WORKS", money_out="500.00"),
            _row("T2", _day(5), "NEFT DR-LOOM WORKS", money_out="500.00"),
        ]
        matches = assign_flows(rows, flows)
        self.assertEqual({i: m.flow.flow_id for i, m in matches.items()}, {0: "bill:NOV", 1: "bill:DEC"})
        only_later = assign_flows(rows[1:], flows)
        self.assertEqual(only_later[0].flow.flow_id, "bill:DEC")

    def test_each_flow_is_used_once(self) -> None:
        flows = _flows(bills=[_bill("B1", "Loom Works", "500.00", _day(1), invoice_no="LW-1")])
        rows = [
            _row("T1", _day(20), "NEFT DR-LOOM WORKS", money_out="500.00"),
            _row("T2", _day(2), "NEFT DR-LOOM WORKS", money_out="500.00"),
        ]
        matches = assign_flows(rows, flows)
        self.assertEqual({i: m.flow.flow_id for i, m in matches.items()}, {1: "bill:B1"})

    def test_payout_name_needs_the_right_amount_and_date(self) -> None:
        flows = _flows(settlements=[_settlement("pay_1", "2100.00", "HDFCR52026120801", _day(8))])
        narration = "NEFT CR-YESB0000001-RAZORPAY SOFTWARE PRIVATE LIMITED"
        for on, expected in ((_day(7), True), (_day(15), True), (_day(16), False), (_day(17, 1, 2027), False)):
            with self.subTest(on=on):
                matches = assign_flows([_row("T1", on, narration, money_in="2100.00")], flows)
                self.assertEqual(bool(matches), expected)
        self.assertEqual(
            assign_flows([_row("T1", _day(8), narration, money_in="2099.00")], flows), {}
        )
        self.assertEqual(
            assign_flows([_row("T1", _day(8), "NEFT CR-CASHFREE", money_in="2100.00")], flows), {}
        )

    def test_payout_name_match_even_when_bank_prints_its_own_number(self) -> None:
        flows = _flows(settlements=[_settlement("pay_1", "2100.00", "HDFCR52026120801", _day(8))])
        rows = [_row("T1", _day(9), "NEFT CR-RAZORPAY", utr="N999999999999", money_in="2100.00")]
        match = assign_flows(rows, flows)[0]
        self.assertEqual((match.how, match.amount_exact), ("name", True))

    def test_reference_inside_the_narration_and_leading_zeros(self) -> None:
        flows = _flows(
            settlements=[
                _settlement("pay_1", "100.00", "HDFCR52026120801"),
                _settlement("pay_2", "200.00", "000412345678"),
            ]
        )
        rows = [
            _row("T1", _day(30), "NEFT CR-HDFCR52026120801-SOMEONE", money_in="100.00"),
            _row("T2", _day(30), "IMPS CR", utr="4123 45678", money_in="200.00"),
        ]
        matches = assign_flows(rows, flows)
        self.assertEqual({i: m.how for i, m in matches.items()}, {0: "reference", 1: "reference"})
        padded = [_row("T3", _day(30), "IMPS CR 00000412345678", money_in="200.00")]
        self.assertEqual(assign_flows(padded, flows)[0].flow.reference, "000412345678")
        inside = [_row("T4", _day(30), "NEFT CR-XHDFCR520261208019", money_in="100.00")]
        self.assertEqual(assign_flows(inside, flows), {})

    def test_exact_amount_line_wins_over_a_line_with_another_amount(self) -> None:
        flows = _flows(settlements=[_settlement("pay_1", "100.00", "HDFCR52026120801")])
        rows = [
            _row("T1", _day(9), "NEFT CR", utr="HDFCR52026120801", money_in="90.00"),
            _row("T2", _day(9), "NEFT CR", utr="HDFCR52026120801", money_in="100.00"),
        ]
        matches = assign_flows(rows, flows)
        self.assertEqual(list(matches), [1])

    def test_amount_differs_is_a_mismatch(self) -> None:
        flows = _flows(settlements=[_settlement("pay_1", "1951.82", "RZP20261205001", _day(5))])
        rows = [_row("T1", _day(5), "NEFT CR-RAZORPAY", utr="RZP20261205001", money_in="1900.00")]
        result = _recon(rows, flows)
        self.assertEqual(_status(result, "T1"), BankMatchStatus.UTR_AMOUNT_MISMATCH)
        self.assertEqual(result.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(
            _narrations(result, "BANK_UTR_AMOUNT_MISMATCH"),
            ["The bank shows ₹1,900.00 for the Razorpay payout of 5 Dec 2026, but ₹1,951.82 was expected."],
        )
        self.assertEqual(result.missing_expected_credits_count, 0)

    def test_marketplace_line_status_and_ledger_account(self) -> None:
        flows = _flows(
            marketplace_payouts=[
                MarketplacePayout(
                    channel="amazon_in", reference="11500000001", paid_on=_day(9), amount=D("1045.00")
                )
            ]
        )
        rows = [_row("T1", _day(10), "NEFT CR-AMAZON SELLER SERVICES", money_in="1045.00")]
        result = _recon(rows, flows)
        self.assertEqual(_status(result, "T1"), BankMatchStatus.MATCHED_MARKETPLACE_PAYOUT)
        self.assertEqual(result.lines[0].ledger_account, "Marketplace_Clearing_Asset")
        self.assertEqual(result.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(
            sum((p.dr for p in result.trial_balance), D("0")),
            sum((p.cr for p in result.trial_balance), D("0")),
        )


class TestTexts(unittest.TestCase):
    def test_all_lines_known_summary(self) -> None:
        flows = _flows(settlements=[_settlement("pay_1", "129021.41", "HDFCR52026120801")])
        result = _recon(
            [_row("T1", _day(9), "NEFT CR", utr="HDFCR52026120801", money_in="129021.41")], flows
        )
        self.assertEqual(result.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(
            result.plain_english_summary,
            "The 1 line matches your payouts and bills. Closing balance ₹1,29,021.41.",
        )

    def test_unknown_lines_texts_are_plain_and_cut(self) -> None:
        long_text = "NEFT CR-" + "A" * 120 + "\x07\u202eEND"
        result = _recon(
            [
                _row("T1", _day(8), long_text, money_in="3073.59"),
                _row("T2", _day(14), "UPI DR-PERSONAL", money_out="500.00"),
            ],
            [],
        )
        shown = "NEFT CR-" + "A" * 72
        self.assertEqual(
            _narrations(result, "UNMATCHED_BANK_CREDIT"),
            [f'₹3,073.59 came in on 8 Dec 2026 ("{shown}"). Lemon does not know this payment yet.'],
        )
        self.assertEqual(
            _narrations(result, "UNMATCHED_BANK_DEBIT"),
            ['₹500.00 went out on 14 Dec 2026 ("UPI DR-PERSONAL"). Add the bill if this was for the business.'],
        )
        self.assertEqual(
            result.plain_english_summary,
            "0 of 2 lines match your payouts and bills. 2 lines need a look (₹3,573.59). "
            "Closing balance ₹2,573.59.",
        )

    def test_a_tax_payment_asks_for_the_challan_not_for_a_bill(self) -> None:
        for narration, hint in (
            ("TAX DR-GST PMT-06 CHALLAN DEC2026", "Looks like a tax payment."),
            ("NEFT DR-CBDT TDS 194C", "Looks like a tax payment."),
            ("UPI DR-CHALLANI TRADERS", "Add the bill if this was for the business."),
        ):
            result = _recon([_row("T-1", _day(14), narration, money_out="7070.00")], [])
            self.assertTrue(result.lines[0].plain_english_note.startswith(hint), narration)
            self.assertIn(hint, _narrations(result, "UNMATCHED_BANK_DEBIT")[0])

    def test_missing_payout_text_and_edge_payouts_not_reported(self) -> None:
        flows = _flows(
            first_day=_day(5),
            last_day=_day(14),
            settlements=[
                _settlement("pay_1", "2100.00", "UTRMISSING001", _day(8)),
                _settlement("pay_2", "10.00", "UTRBEFORE0001", _day(2)),
                _settlement("pay_3", "20.00", "UTRRECENT0001", _day(13)),
            ],
        )
        result = _recon([_row("T1", _day(9), "UPI DR-X", money_out="5.00")], flows)
        self.assertEqual(result.missing_expected_credits_count, 1)
        self.assertEqual(result.missing_expected_credits_inr, D("2100.00"))
        self.assertEqual([f.reference for f in result.missing_flows], ["UTRMISSING001"])
        self.assertEqual(
            _narrations(result, "EXPECTED_PAYOUT_NOT_IN_BANK"),
            [
                "The Razorpay payout of ₹2,100.00 (8 Dec 2026) is not in this statement. "
                "If it went to another account, ignore this."
            ],
        )
        self.assertIn(
            "1 payout is not in this statement (₹2,100.00).", result.plain_english_summary
        )

    def test_22_missing_payouts_give_one_line(self) -> None:
        settlements = [
            _settlement(f"pay_{n}", "20545.45" if n else "20545.55", f"UTRGONE{n:06d}", _day(8))
            for n in range(22)
        ]
        flows = _flows(settlements=settlements)
        result = _recon([_row("T1", _day(20), "UPI DR-X", money_out="5.00")], flows)
        self.assertEqual(_narrations(result, "EXPECTED_PAYOUT_NOT_IN_BANK"), [])
        self.assertEqual(
            _narrations(result, "PAYOUTS_NOT_IN_THIS_ACCOUNT"),
            [
                "None of the 22 Razorpay payouts (₹4,52,000.00) are in this statement. "
                "Is this the right bank account?"
            ],
        )
        self.assertEqual(result.missing_expected_credits_count, 22)

    def test_missing_payouts_stay_single_when_one_of_that_kind_was_found(self) -> None:
        settlements = [
            _settlement(f"pay_{n}", f"{100 + n}.00", f"UTRGONE{n:06d}", _day(8)) for n in range(4)
        ]
        flows = _flows(settlements=settlements)
        result = _recon(
            [_row("T1", _day(9), "NEFT CR", utr="UTRGONE000000", money_in="100.00")], flows
        )
        self.assertEqual(len(_narrations(result, "EXPECTED_PAYOUT_NOT_IN_BANK")), 3)
        self.assertEqual(_narrations(result, "PAYOUTS_NOT_IN_THIS_ACCOUNT"), [])


class _ApiCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "bank_match.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.headers = {"X-Lemon-CSRF": token}

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def _post(self, path: str, **kwargs: object):
        return self.client.post(path, headers=self.headers, **kwargs)  # type: ignore[arg-type]

    def _profile(self) -> None:
        response = self._post(
            "/api/v1/workspace/profile",
            json={
                "brand_name": "Bank Match Brand",
                "brand_gstin": BRAND_GSTIN,
                "brand_state": "MH",
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
        )
        self.assertEqual(response.status_code, 200, response.text)

    def _upload(self, statement: str, **data: str) -> dict:
        response = self._post(
            "/api/v1/banking/upload-csv",
            files={"file": ("statement.csv", statement.encode(), "text/csv")},
            data=data,
        )
        body = response.json()
        self.assertIn(response.status_code, (200, 422), response.text)
        return body.get("result", body)

    def _sales(self, razorpay: str = "", shiprocket: str = "") -> None:
        response = self._post(
            "/api/v1/workspace/sales/save",
            json={
                "seller_state": "MH",
                "shopify_csv": _shopify_one_order(),
                "razorpay_csv": razorpay,
                "shiprocket_csv": shiprocket,
                "recon_date": "2026-12-31",
            },
        )
        self.assertIn(response.status_code, (200, 422), response.text)
        self.assertNotIn("error", response.json())


def _shopify_one_order() -> str:
    from tests.ship_builders import shopify_csv, shopify_order

    return shopify_csv(shopify_order("#701", "2026-12-05", "1050.00", "50.00"))


class TestSampleBrand(_ApiCase):
    SUMMARY = (
        "7 of 9 lines match your payouts and bills. 2 lines need a look (₹11,570.00). "
        "Closing balance ₹1,29,021.41. " + FEE_GST_SENTENCE
    )

    def test_sample_brand_finds_seven_of_nine(self) -> None:
        self.assertEqual(self._post("/api/v1/workspace/seed-sample", json={}).status_code, 200)
        statement = SAMPLE_STATEMENT.read_text(encoding="utf-8")
        result = self._upload(statement, opening_balance="250000.00")
        self.assertEqual(result["matched_count"], 7, result["plain_english_summary"])
        self.assertEqual(result["rows_processed"], 9)
        self.assertEqual(result["plain_english_summary"], self.SUMMARY)
        self.assertEqual(result["missing_expected_credits_count"], 0)
        left = [l["txn_id"] for l in result["lines"] if l["status"] == "unmatched_suspense"]
        self.assertEqual(left, ["BNK-07", "BNK-09"])

        again = self._upload(statement, opening_balance="250000.00")
        self.assertEqual(again["matched_count"], 7)

        run = self.client.get("/api/v1/banking/runs").json()["runs"][0]
        self.assertEqual([l["txn_id"] for l in run["result"]["lines"]], ["BNK-07", "BNK-09"])
        self.assertEqual(run["result"]["trial_balance"], [])
        self.assertEqual(
            [s["txn_id"] for s in run["result"]["suspense_suggestions"]], ["BNK-07", "BNK-09"]
        )
        self.assertEqual(run["matched_count"], 7)
        self.assertEqual(run["rows_processed"], 9)

    def test_reconcile_endpoint_without_flows_uses_saved_ones(self) -> None:
        self.assertEqual(self._post("/api/v1/workspace/seed-sample", json={}).status_code, 200)
        response = self._post(
            "/api/v1/banking/reconcile",
            json={
                "opening_balance": "250000.00",
                "statement_csv": SAMPLE_STATEMENT.read_text(encoding="utf-8"),
            },
        )
        self.assertEqual(response.json()["result"]["plain_english_summary"], self.SUMMARY)


class TestSavedData(_ApiCase):
    def test_statement_before_any_sales_still_works(self) -> None:
        self._profile()
        result = self._upload(
            _statement([("2026-12-08", "NEFT CR-RAZORPAY", "X1", "", "100.00")])
        )
        self.assertEqual(result["safe_end_state"], "needs_review")
        self.assertEqual(result["matched_count"], 0)
        self.assertEqual(result["missing_expected_credits_count"], 0)

    def test_saved_sales_and_bills_are_found_and_companies_stay_apart(self) -> None:
        self._profile()
        self._sales(
            razorpay=razorpay_csv(
                [
                    payment("#701", "1050.00", settlement_utr="HDFCR52026120801", settled_at="2026-12-08"),
                    payment("#702", "1050.00", settlement_utr="HDFCR52026120801", settled_at="2026-12-08"),
                ]
            ),
            shiprocket=shiprocket_csv(
                [
                    shipment(
                        "#701", "1499.00", mode="COD", cod="1499.00", Remitted_Amount="1499.00",
                        Remittance_UTR="SRUTR0000001", Remittance_Date="2026-12-09",
                    )
                ]
            ),
        )
        self.store.save_purchase_bill(
            PurchaseBillDraft(
                bill_id="LW-8",
                vendor_name="Loom Works Pvt Ltd",
                vendor_gstin="27AABCP3322K1ZI",
                invoice_no="LW-8",
                invoice_date=date(2026, 12, 6),
                hsn_or_sac="5208",
                taxable_value=D("10000.00"),
                cgst=D("900.00"),
                sgst=D("900.00"),
                total_amount=D("11800.00"),
                founder_approved=True,
            )
        )
        statement = _statement(
            [
                ("2026-12-08", "NEFT CR-RAZORPAY SOFTWARE", "N1", "", "2100.00"),
                ("2026-12-10", "NEFT CR-BIGFOOT RETAIL SOLUTIONS", "N2", "", "1499.00"),
                ("2026-12-12", "NEFT DR-LOOM WORKS PVT LTD", "N3", "11800.00", ""),
            ]
        )
        result = self._upload(statement)
        self.assertEqual(result["safe_end_state"], "auto_verified", result["plain_english_summary"])
        self.assertEqual(
            [l["status"] for l in result["lines"]],
            ["matched_razorpay_payout", "matched_cod_remittance", "matched_vendor_bill"],
        )

        created = self._post(
            "/api/v1/workspace/companies",
            json={"brand_name": "Other Brand", "gstin": "29AABCL1234C1Z0", "state_code": "KA"},
        )
        self.assertIn(created.status_code, (200, 201), created.text)
        other_id = created.json().get("company_id") or created.json()["company"]["company_id"]
        self.store.set_active_company_id(other_id)
        other = self._upload(statement)
        self.assertEqual(other["matched_count"], 0, other["plain_english_summary"])
        self.assertEqual(other["missing_expected_credits_count"], 0)

    def test_a_bill_paid_in_an_earlier_statement_is_not_matched_again(self) -> None:
        self._profile()
        self.store.save_purchase_bill(
            PurchaseBillDraft(
                bill_id="RENT-NOV",
                vendor_name="Loom Works Pvt Ltd",
                vendor_gstin="27AABCP3322K1ZI",
                invoice_no="LW-NOV",
                invoice_date=date(2026, 11, 1),
                hsn_or_sac="5208",
                taxable_value=D("10000.00"),
                cgst=D("900.00"),
                sgst=D("900.00"),
                total_amount=D("11800.00"),
                founder_approved=True,
            )
        )
        november = _statement([("2026-11-05", "NEFT DR-LOOM WORKS", "N1", "11800.00", "")])
        self.assertEqual(self._upload(november)["matched_count"], 1)
        self.assertEqual(self._upload(november)["matched_count"], 1)
        december = _statement([("2026-12-05", "NEFT DR-LOOM WORKS", "N2", "11800.00", "")])
        self.assertEqual(self._upload(december)["matched_count"], 0)


AMAZON_SETTLEMENT_HEADER = [
    "Settlement ID", "Settlement Start Date", "Settlement End Date", "Deposit Date",
    "Total Amount", "Currency", "Transaction Type", "Order ID", "SKU", "Posted Date",
    "Amount Type", "Amount Description", "Amount",
]


def _amazon_settlement(settlement_id: str, deposit: str, amount: str, currency: str = "INR") -> str:
    blank = [""] * 6
    rows = [
        AMAZON_SETTLEMENT_HEADER,
        [settlement_id, "01.12.2026", "08.12.2026", f"{deposit} 10:00:00 UTC", amount, currency, *([""] * 7)],
        [*blank, "Order", "ORD-1", "SKU-A", "08.12.2026 10:00:00 UTC", "ItemPrice", "Principal", amount],
    ]
    buffer = io.StringIO()
    csv.writer(buffer, delimiter="\t", lineterminator="\n").writerows(rows)
    return buffer.getvalue()


def _flipkart_settlement(rows: list[tuple[str, str, str, str]]) -> str:
    """rows: (NEFT id, payment date, order id, bank settlement value)."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        ["NEFT ID", "Payment Date", "Order ID", "Order Item ID", "Order Item Value",
         "Marketplace Fee", "Taxes", "TCS", "TDS", "Bank Settlement Value"]
    )
    for number, (neft, paid_on, order, value) in enumerate(rows, start=1):
        writer.writerow([neft, paid_on, order, f"{order}-{number}", "1050.00", "0", "0", "0", "0", value])
    return buffer.getvalue()


class TestMarketplacePayoutsSaved(_ApiCase):
    def setUp(self) -> None:
        super().setUp()
        self._profile()

    def _import(self, channel: str, settlement_csv: str) -> None:
        from tests.test_ship_marketplace_sales import (
            _amazon_csv,
            _amazon_row,
            _flipkart_csv,
            _flipkart_row,
        )

        if channel == "amazon_in":
            report = _amazon_csv([_amazon_row(invoice="INV-1", invoice_date="08/12/2026")])
        else:
            report = _flipkart_csv([_flipkart_row(invoice="FK-1", invoice_date="08/12/2026")])
        response = self._post(
            "/api/v1/multichannel/import-csv",
            json={
                "channel": channel,
                "tax_report_csv": report,
                "settlement_csv": settlement_csv,
                "recon_date": "2027-01-15",
            },
        )
        self.assertIn(response.status_code, (200, 422), response.text)

    def _payouts(self, channel: str) -> list[dict[str, str]]:
        run = self.store.list_marketplace_sales_runs(channel=channel)[0]
        return sorted(run.summary.get("payouts", []), key=lambda p: p["reference"])

    def test_amazon_payout_is_saved_merged_and_found(self) -> None:
        self._import("amazon_in", _amazon_settlement("11500000001", "09.12.2026", "1045.00"))
        self.assertEqual(
            self._payouts("amazon_in"),
            [{"channel": "amazon_in", "reference": "11500000001", "paid_on": "2026-12-09", "amount": "1045.00"}],
        )
        runs_before = len(self.store.list_marketplace_sales_runs(channel="amazon_in"))
        self._import("amazon_in", _amazon_settlement("11500000001", "09.12.2026", "1045.00"))
        self.assertEqual(len(self.store.list_marketplace_sales_runs(channel="amazon_in")), runs_before)

        self._import("amazon_in", _amazon_settlement("11500000002", "10.12.2026", "700.00"))
        self._import("amazon_in", _amazon_settlement("11500000001", "09.12.2026", "1040.00"))
        self.assertEqual(
            [(p["reference"], p["amount"]) for p in self._payouts("amazon_in")],
            [("11500000001", "1040.00"), ("11500000002", "700.00")],
        )
        self._import("amazon_in", "")
        self.assertEqual(len(self._payouts("amazon_in")), 2)

        result = self._upload(
            _statement(
                [
                    ("2026-12-09", "NEFT CR-AMAZON SELLER SERVICES", "N1", "", "1040.00"),
                    ("2026-12-10", "NEFT CR-AMAZON SELLER SERVICES", "N2", "", "700.00"),
                ]
            )
        )
        self.assertEqual(result["safe_end_state"], "auto_verified", result["plain_english_summary"])
        self.assertEqual(
            [l["status"] for l in result["lines"]], ["matched_marketplace_payout"] * 2
        )

    def test_flipkart_payout_sums_one_transfer_and_is_found(self) -> None:
        self._import(
            "flipkart",
            _flipkart_settlement(
                [
                    ("AXISCN0012345678", "08/12/2026", "OD1", "900.00"),
                    ("AXISCN0012345678", "09/12/2026", "OD2", "-100.00"),
                    ("", "09/12/2026", "OD3", "55.00"),
                ]
            ),
        )
        self.assertEqual(
            self._payouts("flipkart"),
            [{"channel": "flipkart", "reference": "AXISCN0012345678", "paid_on": "2026-12-09", "amount": "800.00"}],
        )
        result = self._upload(
            _statement([("2026-12-10", "NEFT CR-AXISCN0012345678-FKRT", "", "", "800.00")])
        )
        self.assertEqual(result["safe_end_state"], "auto_verified", result["plain_english_summary"])

    def test_payout_in_another_currency_is_not_saved(self) -> None:
        self._import("amazon_in", _amazon_settlement("11500000009", "09.12.2026", "10.00", "USD"))
        self.assertEqual(self._payouts("amazon_in"), [])


if __name__ == "__main__":
    unittest.main()
