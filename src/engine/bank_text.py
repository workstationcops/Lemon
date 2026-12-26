"""The sentences a founder reads about a bank statement. Calm, short, plain English."""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal

from src.engine.inbox_sales import format_inr
from src.schema import ExpectedBankFlow

ZERO = Decimal("0.00")
MAX_BANK_TEXT = 80
UNKNOWN_MONEY_IN = "Lemon does not know this payment yet."
UNKNOWN_MONEY_OUT = "Add the bill if this was for the business."
TAX_PAYMENT = "Looks like a tax payment. Keep the challan for your CA."
_TAX_WORDS = frozenset({"CHALLAN", "CBIC", "CBDT", "CPIN", "GSTN", "TDS"})
_WORD_RE = re.compile(r"[A-Z]+")


def rupees(amount: Decimal) -> str:
    """₹1,29,021.41; paise are always shown, as on the statement."""
    text = format_inr(amount)
    return text if "." in text else f"{text}.00"


def day(value: date) -> str:
    return f"{value.day} {value.strftime('%b %Y')}"


def bank_text(raw: str) -> str:
    """Text from a bank file or a bill is untrusted: one short line, no control characters."""
    clean = "".join(" " if unicodedata.category(c).startswith("C") else c for c in raw)
    return " ".join(clean.split())[:MAX_BANK_TEXT].rstrip()


def flow_label(flow: ExpectedBankFlow) -> str:
    """'Razorpay payout', 'Loom Works bill' and so on."""
    party = bank_text(flow.party_name)
    if flow.flow_kind == "razorpay_payout":
        return "Razorpay payout"
    if flow.flow_kind == "cod_remittance":
        return "Shiprocket COD payout"
    if flow.flow_kind == "marketplace_payout":
        return f"{party} payout"
    if flow.flow_kind == "tax_challan":
        return "tax payment"
    if flow.flow_kind == "vendor_bill":
        return f"{party} bill" if party else "supplier bill"
    return "payout"


def matched_note(flow: ExpectedBankFlow, how: str) -> str:
    reference = bank_text(flow.reference)
    note = f"Matched the {flow_label(flow)}{f' ({reference})' if reference else ''}."
    return f"{note} Matched by name, amount and date." if how == "name" else note


def matched_fx_note(
    flow: ExpectedBankFlow, booked: Decimal, debited: Decimal, fx_diff: Decimal
) -> str:
    reference = bank_text(flow.reference)
    ref_part = f" ({reference})" if reference else ""
    kind = "loss" if fx_diff > ZERO else "gain"
    return (
        f"Matched the {flow_label(flow)}{ref_part}: booked {rupees(booked)}, bank debited "
        f"{rupees(debited)} ({rupees(abs(fx_diff))} foreign exchange {kind} booked automatically)."
    )


def money_out_hint(narration: str) -> str:
    """What to do with a payment Lemon does not know. A tax payment has no bill."""
    is_tax = not _TAX_WORDS.isdisjoint(_WORD_RE.findall(narration.upper()))
    return TAX_PAYMENT if is_tax else UNKNOWN_MONEY_OUT


def unknown_line(amount: Decimal, on: date, narration: str, *, money_in: bool) -> str:
    moved, advice = (
        ("came in", UNKNOWN_MONEY_IN) if money_in else ("went out", money_out_hint(narration))
    )
    return f'{rupees(amount)} {moved} on {day(on)} ("{bank_text(narration)}"). {advice}'


def amount_differs(flow: ExpectedBankFlow, amount: Decimal) -> str:
    dated = f" of {day(flow.expected_date)}" if flow.expected_date else ""
    return (
        f"The bank shows {rupees(amount)} for the {flow_label(flow)}{dated}, "
        f"but {rupees(flow.expected_amount)} was expected."
    )


def payout_missing(flow: ExpectedBankFlow) -> str:
    dated = f" ({day(flow.expected_date)})" if flow.expected_date else ""
    return (
        f"The {flow_label(flow)} of {rupees(flow.expected_amount)}{dated} is not in this "
        "statement. If it went to another account, ignore this."
    )


def payouts_all_missing(label: str, count: int, total: Decimal) -> str:
    return (
        f"None of the {count} {label}s ({rupees(total)}) are in this statement. "
        "Is this the right bank account?"
    )


def fee_gst_waiting(gst: Decimal, narration: str) -> str:
    return (
        f'{rupees(gst)} GST on a bank fee ("{bank_text(narration)}") can be claimed once the '
        "bank's invoice shows in your GST credit file."
    )


def statement_summary(
    *,
    lines: int,
    matched: int,
    unknown: int,
    unknown_amount: Decimal,
    closing: Decimal,
    missing: int,
    missing_amount: Decimal,
    fee_gst: Decimal,
) -> str:
    if unknown:
        lead = f"{matched} of {lines} {'line matches' if lines == 1 else 'lines match'}"
    else:
        lead = "The 1 line matches" if lines == 1 else f"All {lines} lines match"
    parts = [f"{lead} your payouts and bills."]
    if unknown:
        needs = "line needs" if unknown == 1 else "lines need"
        parts.append(f"{unknown} {needs} a look ({rupees(unknown_amount)}).")
    parts.append(f"Closing balance {rupees(closing)}.")
    if missing:
        are = "payout is" if missing == 1 else "payouts are"
        parts.append(f"{missing} {are} not in this statement ({rupees(missing_amount)}).")
    if fee_gst > ZERO:
        parts.append(
            f"{rupees(fee_gst)} GST on bank fees can be claimed once the bank's invoice shows "
            "in your GST credit file."
        )
    return " ".join(parts)
