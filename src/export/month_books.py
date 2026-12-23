"""The sales of one month as balanced entries for the CA.

The CA pack and the Tally download both use these entries, so they always show the same books.
GST on sales here is the GST of the return: a credit note counts in the month of its own date,
also when the order was sold earlier, and marketplace invoices are included.
"""

from __future__ import annotations

import calendar
import json
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from decimal import Decimal

from src.db.migrations import date_to_return_period
from src.engine.gstr2b import month_year_label
from src.schema import CreditNote, GSPOutwardSupplyLine, Posting, SalesReconSummary, Voucher

ZERO = Decimal("0.00")
RETURN_KINDS = frozenset({"cdnr_credit_note", "cdnur_credit_note", "nil_rated_return"})
# Sold in one month and returned in another: open between the two months, closed over both.
RETURNS_CLEARING = "Returns_Clearing_Asset"
BANK = "Bank_Account"
# Links the sales entry with the bank entry of the same month and is always zero in the end.
PAYOUTS_CLEARING = "Payouts_Clearing_Asset"
_GST_ACCOUNTS = frozenset({"Output_IGST", "Output_CGST", "Output_SGST", "Output_Cess"})


class MonthBooksError(ValueError):
    """The saved sales of a month cannot be turned into balanced entries."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def clearing_account(channel: str) -> str:
    """The account for what a marketplace still owes, for example Amazon_Clearing_Asset."""
    return f"{channel.replace(' ', '_')}_Clearing_Asset"


def _add(net: dict[str, Decimal], account: str, amount: Decimal) -> None:
    net[account] = net.get(account, ZERO) + amount


def _entry(day: date, purpose: str, net: Mapping[str, Decimal]) -> list[Voucher]:
    """One entry from signed amounts (a debit is positive), or none if all are zero."""
    lines = tuple(
        Posting(account=account, dr=max(amount, ZERO), cr=max(-amount, ZERO))
        for account, amount in net.items()
        if amount != ZERO
    )
    return [Voucher(posting_date=day, purpose=purpose, lines=lines)] if lines else []


def _add_credit_note(net: dict[str, Decimal], note: CreditNote, sign: int) -> None:
    """Book a credit note against the returns account, or take it out again with sign -1."""
    tax = note.igst + note.cgst + note.sgst
    _add(net, "Sales_Returns_RTO", sign * note.taxable_value)
    _add(net, "Output_IGST", sign * note.igst)
    _add(net, "Output_CGST", sign * note.cgst)
    _add(net, "Output_SGST", sign * note.sgst)
    # GST that is on hold, for example because the customer's state is missing, stays on hold.
    _add(net, "Sales_Tax_Suspense", sign * (note.total_value - note.taxable_value - tax))
    _add(net, RETURNS_CLEARING, -sign * note.total_value)


def _saved_sales(summary: SalesReconSummary) -> dict[str, Decimal]:
    net: dict[str, Decimal] = {}
    for posting in summary.trial_balance:
        if posting.dr < ZERO or posting.cr < ZERO:
            raise MonthBooksError(
                "INVALID_SALES_TRIAL_BALANCE_LINE",
                f"Sales trial balance posting '{posting.account}' has negative debit or credit.",
            )
        _add(net, posting.account, posting.dr - posting.cr)
    difference = sum(net.values(), ZERO)
    if difference != ZERO:
        raise MonthBooksError(
            "UNBALANCED_SALES_TRIAL_BALANCE",
            f"Sales trial balance is unbalanced: Dr - Cr = {difference}.",
        )
    return net


def month_sales_vouchers(
    period: str,
    *,
    sales_summary: SalesReconSummary | None,
    credit_notes: Sequence[CreditNote],
    marketplace_sales: Mapping[str, Sequence[GSPOutwardSupplyLine]],
) -> list[Voucher]:
    """The month's entries: website sales, bank money, earlier months' returns, marketplaces.

    ``credit_notes`` are all credit notes dated in this month. Every entry has the last day of
    the month and a fixed number, so importing a corrected month updates it in Tally.
    """
    month = month_year_label(period)
    year, month_no = int(period[2:]), int(period[:2])
    last_day = date(year, month_no, calendar.monthrange(year, month_no)[1])

    own_notes = sales_summary.credit_notes if sales_summary is not None else ()
    sales = _saved_sales(sales_summary) if sales_summary is not None else {}
    for note in own_notes:
        if date_to_return_period(note.credit_note_date) != period:
            _add_credit_note(sales, note, -1)
    # Tally keeps bank accounts out of journals, so the bank money is a receipt or a payment.
    bank = sales.pop(BANK, ZERO)
    _add(sales, PAYOUTS_CLEARING, bank)
    vouchers = _entry(
        last_day,
        f"Consolidated Sales & Settlement Summary, {month} (Ref SALES-{period})",
        sales,
    )
    bank_text = "Payouts received by bank" if bank > ZERO else "Money paid back to customers by bank"
    vouchers += _entry(
        last_day,
        f"{bank_text}, {month} (Ref BANK-{period})",
        {BANK: bank, PAYOUTS_CLEARING: -bank},
    )

    returns: dict[str, Decimal] = {}
    own_numbers = {note.credit_note_no for note in own_notes}
    for note in credit_notes:
        if note.credit_note_no not in own_numbers:
            _add_credit_note(returns, note, 1)
    vouchers += _entry(
        last_day,
        f"Consolidated Sales Returns in {month} of goods sold earlier (Ref RETURNS-{period})",
        returns,
    )

    for channel, lines in marketplace_sales.items():
        net: dict[str, Decimal] = {}
        for line in lines:
            returned = line.supply_kind.strip().lower() in RETURN_KINDS
            sign = 1 if returned else -1
            _add(
                net,
                "Sales_Returns_RTO" if returned else "Sales_Revenue",
                sign * line.taxable_value,
            )
            _add(net, "Output_IGST", sign * line.igst)
            _add(net, "Output_CGST", sign * line.cgst)
            _add(net, "Output_SGST", sign * line.sgst)
            _add(net, "Output_Cess", sign * line.cess)
        _add(net, clearing_account(channel), -sum(net.values(), ZERO))
        number = f"{channel.upper().replace(' ', '-')}-{period}"
        vouchers += _entry(
            last_day,
            f"Consolidated Sales on {channel}, {month}, before its fees (Ref {number})",
            net,
        )
    return vouchers


def ordered_total(summary: SalesReconSummary) -> Decimal:
    """The Shopify orders of the month with GST, before anything came back."""
    return summary.net_gst_sales_total + summary.rto_credit_notes_total


def sales_after_returns(
    summary: SalesReconSummary, credit_notes: Iterable[CreditNote]
) -> Decimal:
    """The orders of the month less the credit notes of the month, as the GST return has them.

    ``summary.net_gst_sales_total`` is something else: it takes off what came back from these
    orders in any later month.
    """
    return ordered_total(summary) - sum((note.total_value for note in credit_notes), ZERO)


def gst_on_sales(postings: Iterable[Posting]) -> Decimal:
    """GST on sales in the books, after returns."""
    return sum((p.cr - p.dr for p in postings if p.account in _GST_ACCOUNTS), ZERO)


def gst_on_sales_in_return(gstr3b_json: str) -> Decimal:
    """GST on sales in the GSTR-3B file: Table 3.1 (a) and (b)."""
    table = json.loads(gstr3b_json, parse_float=Decimal)["sup_details"]
    return sum(
        (
            Decimal(table[row].get(head, ZERO))
            for row in ("osup_det", "osup_zero")
            for head in ("iamt", "camt", "samt", "csamt")
        ),
        ZERO,
    )
