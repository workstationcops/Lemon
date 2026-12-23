"""The words and figures every answer about the books is built from."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from src.schema import (
    ChatBill,
    ChatCitation,
    ChatCreditFigures,
    ChatHeldCredit,
    ChatMonthFacts,
    ChatReturnFigures,
    VendorWhatsAppNudge,
    WorkspaceStateResponse,
)

ZERO = Decimal("0.00")


_MONTH_NAMES = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


LIST_LINES = 10


def format_inr(amount: Decimal) -> str:
    """Format Decimal cleanly in Indian Rupee system (e.g., Rs 1,23,456.78)."""
    q = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "-" if q < ZERO else ""
    s = f"{abs(q):.2f}"
    int_part, dec_part = s.split(".")
    if len(int_part) <= 3:
        formatted_int = int_part
    else:
        last_three = int_part[-3:]
        other = int_part[:-3]
        chunks: list[str] = []
        while len(other) > 2:
            chunks.insert(0, other[-2:])
            other = other[:-2]
        if other:
            chunks.insert(0, other)
        formatted_int = ",".join(chunks) + "," + last_three
    return f"{sign}Rs {formatted_int}.{dec_part}"


def month_label(period: str) -> str:
    """'122026' -> 'December 2026'; anything that is not a month comes back unchanged."""
    if len(period) == 6 and period.isdigit() and 1 <= int(period[:2]) <= 12:
        return f"{_MONTH_NAMES[int(period[:2]) - 1]} {int(period[2:])}"
    return period


def period_label(periods: tuple[str, ...]) -> str:
    """'October to December 2026', or 'April 2026 to March 2027' across two years."""
    first, last = month_label(periods[0]), month_label(periods[-1])
    if periods[0][2:] == periods[-1][2:]:
        first = first.rsplit(" ", 1)[0]
    return f"{first} to {last}"


def day_label(day: date) -> str:
    return f"{day.day} {_MONTH_NAMES[day.month - 1]} {day.year}"


def reverse_charge_credit(credit: ChatCreditFigures) -> Decimal:
    """Credit for GST the brand pays itself: services from abroad and Indian suppliers."""
    return credit.claimable_self_paid_imports + credit.claimable_self_paid_india


def claimable_credit(credit: ChatCreditFigures) -> Decimal:
    return credit.claimable_from_suppliers + reverse_charge_credit(credit)


def month_bills(facts: ChatMonthFacts) -> tuple[ChatBill, ...]:
    """The bills of the facts' month; every bill when only a workspace is at hand."""
    if facts.todo is None:
        return facts.bills
    return tuple(bill for bill in facts.bills if bill.return_period == facts.period)


def sales_total(facts: ChatMonthFacts) -> Decimal:
    """Shopify after returns plus the marketplaces of the month."""
    total = facts.sales.sales_after_returns if facts.sales is not None else ZERO
    return total + sum((m.sales_incl_gst for m in facts.marketplaces), ZERO)


def gst_on_sales(facts: ChatMonthFacts) -> Decimal | None:
    """GST on all sales of the month, as the return has it."""
    figures = facts.return_figures
    if figures is not None and figures.has_sales:
        return figures.gst_on_sales
    return facts.sales_gst_payable


_HELD_TEXT = {
    "not_reported": "{amount} is held: {name} has not reported invoice {no} yet.",
    "amounts_differ": (
        "{amount} is held: the GST {name} reported on invoice {no} does not match your bill."
    ),
    "tax_kind_differs": "{amount} is held: {name} reported a different kind of GST on invoice {no}.",
    "too_late": (
        "{amount} cannot be claimed any more: the last day for invoice {no} of {name} has passed."
    ),
    "waiting": "{amount} is held: invoice {no} of {name} waits for your OK in To-Do.",
    "error": "{amount} is held: invoice {no} of {name} has an error. Correct it in To-Do.",
    "reverse_charge": (
        "{amount} is held: invoice {no} of {name} needs to be marked as reverse charge in To-Do."
    ),
    "other": "{amount} is held on {name}'s invoice {no}. Open Money & Tax to see why.",
}


def gst_split_lines(figures: ChatReturnFigures, question: str = "") -> list[str]:
    """The cash GST by head, as the portal takes the payment. Heads at zero are left out."""
    amounts = {"IGST": figures.cash_igst, "CGST": figures.cash_cgst, "SGST": figures.cash_sgst}
    parts = [f"{head} {format_inr(value)}" for head, value in amounts.items() if value > ZERO]
    lines = [f"- Pay it as: {', '.join(parts)}."] if parts else []
    asked = dict.fromkeys(re.findall(r"\b(igst|cgst|sgst)\b", question.lower()))
    lines += [
        f"- {head.upper()} to pay: {format_inr(ZERO)}."
        for head in asked
        if amounts[head.upper()] <= ZERO
    ]
    return lines


def held_line(item: ChatHeldCredit) -> str:
    """One held amount with its reason."""
    return "- " + _HELD_TEXT.get(item.reason, _HELD_TEXT["other"]).format(
        amount=format_inr(item.amount), name=item.supplier_name, no=item.invoice_no
    )


def unnamed_held_line(amount: Decimal) -> str:
    return (
        f"- {format_inr(amount)} more is not counted yet, because a bill waits for your OK, has "
        "an error, is not reported by its supplier, or is past its last claim day. Open Money & "
        "Tax to see which."
    )


@dataclass(frozen=True)
class BooksAnswer:
    text: str
    citations: tuple[ChatCitation, ...]


@dataclass
class Answer:
    """The sections of one answer while it is written."""

    facts: ChatMonthFacts
    ws: WorkspaceStateResponse
    question: str
    cites: list[ChatCitation]
    month_used: bool = False

    def cite(self, label: str, value: str, source: str) -> None:
        self.cites.append(ChatCitation(label=label, value=value, source=source))

    @property
    def label(self) -> str:
        return month_label(self.facts.period)

    def month(self) -> str:
        """The month's name, for a sentence that gives a fact of that month."""
        self.month_used = True
        return self.label

    def of_month(self, lead: str = "for") -> str:
        """' for December 2026', or nothing when the facts name no month."""
        label = self.month()
        return f" {lead} {label}" if label else ""

    def for_month(self, sentence: str) -> str:
        """'For December 2026 ...', or the sentence alone when the facts name no month."""
        label = self.month()
        if label:
            return f"For {label} {sentence}"
        return sentence[:1].upper() + sentence[1:]


def plural(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def rupees_text(text: str) -> str:
    return text.replace("₹", "Rs ")


def capped(lines: list[str], limit: int = LIST_LINES) -> list[str]:
    if len(lines) <= limit:
        return lines
    return [*lines[:limit], f"and {len(lines) - limit} more."]


def bill_line(bill: ChatBill) -> str:
    return (
        f"{bill.vendor_name} ({bill.invoice_no or 'no invoice number'}, "
        f"{format_inr(bill.total_amount)}): {bill.summary}"
    )


def bills_total(bills: tuple[ChatBill, ...]) -> Decimal:
    return sum((bill.total_amount for bill in bills), ZERO)


def reminder_line(nudge: VendorWhatsAppNudge) -> str:
    billed = nudge.invoice_date
    dated = f" of {billed.day} {billed:%b %Y}" if billed is not None else ""
    reason = (
        "amounts do not match"
        if nudge.issue_status.value == "value_mismatch"
        else "not reported yet"
    )
    return (
        f"- {nudge.vendor_name} (Invoice {nudge.invoice_no}{dated}): "
        f"holding {format_inr(nudge.stuck_itc)} ({reason})"
    )
