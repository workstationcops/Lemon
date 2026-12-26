"""Which questions Lemon may answer by itself, and the one line it shows for each.

The booking rules in purchase_bills.py run every check first and list their questions. This file
then settles the few questions whose answer is already clear from the bill, the law or an earlier
answer of the founder. Everything else still asks. A hard stop is never settled here.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal

from src.engine.gst import format_fx_rate, format_inr
from src.ingest.document_screen import has_orders_to_reader
from src.ingest.second_look import INVOICE_DATE, INVOICE_NO, TOTAL, VENDOR_GSTIN
from src.schema import (
    ExpenseCategory,
    PurchaseBillDraft,
    ReconciliationException,
    SafeEndState,
)
from src.schemas.bills import PRINTED_FX_RATE, SELL_OR_USE_QUESTION

ZERO = Decimal("0.00")
MIN_CONFIDENCE = Decimal("0.90")

HELD_CODE = "TAKEN_OUT_BY_YOU"
CREDIT_NOTE_CODE = "SUPPLIER_CREDIT_NOTE"

# Section 17(5) limits the credit on these services, so a code alone does not settle them:
# building work, passenger vehicles, insurance, vehicle leasing, clubs and personal care.
_RISKY_SAC_PREFIXES = ("9954", "9964", "9966", "99713", "99731", "99732", "9963", "9995", "9996", "9997")
_SPECIFIC_CATEGORIES = frozenset(
    {
        ExpenseCategory.INVENTORY_GOODS,
        ExpenseCategory.PACKAGING_GOODS,
        ExpenseCategory.META_ADS_SERVICE,
        ExpenseCategory.LOGISTICS_SERVICE,
        ExpenseCategory.PAYMENT_GATEWAY_SERVICE,
    }
)
# The buyer may owe GST on these, even when the supplier has no GST number.
_BUYER_MAY_OWE_GST_RE = re.compile(
    r"\b(?:rent|rental|lease|licen[cs]e fee|lawyer|advocate|legal|transport|transporter|truck|"
    r"lorry|tempo|goods carrier|security|guard|sponsor|sponsorship|director|sitting fee)\b",
    re.IGNORECASE,
)


def is_tampered(draft: PurchaseBillDraft) -> bool:
    """True when the page tells its reader to approve it, also on bills saved by older versions."""
    return draft.tampered or has_orders_to_reader(draft.raw_excerpt)


def _known(draft: PurchaseBillDraft) -> bool:
    """The founder answered for this supplier before."""
    return bool(draft.vendor_memory_id.strip())


def _is_yours(draft: PurchaseBillDraft) -> bool:
    return draft.company_on_bill is True or _known(draft)


def _rate_note(draft: PurchaseBillDraft) -> str:
    day = f" of {draft.fx_rate_date.day} {draft.fx_rate_date:%b}" if draft.fx_rate_date else ""
    return f"the official rate{day}, ₹{format_fx_rate(draft.fx_rate)}"


def _answer(
    question: ReconciliationException,
    draft: PurchaseBillDraft,
    *,
    category: ExpenseCategory,
    blocked_itc: Decimal,
    claims_credit: bool,
    is_foreign_software: bool,
) -> str | None:
    """The reason that settles one question, or None when only the founder can answer it."""
    code = question.code
    currency = (draft.currency or "INR").strip().upper()
    has_official_rate = (
        draft.fx_rate > ZERO
        and bool(draft.fx_rate_source.strip())
        and draft.fx_rate_source != PRINTED_FX_RATE
    )
    if code == CREDIT_NOTE_CODE:
        return (
            f"Supplier credit note. It lowers your cost by {format_inr(draft.taxable_value)}"
            + (f" and your GST credit by {format_inr(question.amount_diff)}" if claims_credit else "")
            + "."
        )
    if code == "FOREIGN_SAAS_RCM_REQUIRED":
        gst = f"You pay {format_inr(question.amount_diff)} GST yourself and claim it back."
        if not (is_foreign_software or _known(draft)):
            return None  # goods from abroad come with customs papers, which Lemon has not seen
        if draft.usd_amount <= ZERO:
            return f"Foreign software you approved before. {gst}" if _known(draft) else None
        if draft.fx_rule == "bill" and draft.fx_rate > ZERO:
            return f"{currency} bill, booked at the rate on the bill. {gst}"
        return f"{currency} bill, booked at {_rate_note(draft)}. {gst}" if has_official_rate else None
    if code == "FX_RATE_DIFFERENCE":
        if not has_official_rate:
            return None
        return f"{currency} bill, booked at {_rate_note(draft)}, not the rate on the bill."
    if code == "SEC_17_5_BLOCKED_CREDIT" and _is_yours(draft):
        return "Food or personal use gives no GST credit, so it is a normal expense."
    if code == "OTHER_STATE_CGST_SGST_INELIGIBLE" and _is_yours(draft):
        return "It charges another state's GST, which you cannot claim, so it is a normal expense."
    if code == "ITC_TIME_BARRED" and _is_yours(draft):
        return "The last day to claim its GST has passed, so it is a normal expense."
    if code == "UNREGISTERED_VENDOR_NO_ITC":
        words = " ".join((draft.vendor_name, draft.description, draft.expense_bucket_hint))
        if _known(draft) or (
            draft.description.strip() and not _BUYER_MAY_OWE_GST_RE.search(words)
        ):
            return "The supplier has no GST number, so it is a normal expense without GST credit."
        return None
    if code == "UNUSUAL_EFFECTIVE_GST_RATE" and blocked_itc > ZERO and not claims_credit:
        return ""  # no credit is taken, so the odd rate changes nothing
    if code == "TAX_CLASSIFICATION_NEEDS_REVIEW":
        why = draft.tax_classifier_reason.strip()
        if why.startswith("Your company's name") or "injection" in why.lower():
            return None
        if blocked_itc > ZERO and not claims_credit and _is_yours(draft):
            return ""
        if _known(draft) and draft.founder_category is not None:
            return ""
        if why == SELL_OR_USE_QUESTION:
            return None
        sac = re.sub(r"[^0-9]", "", draft.hsn_or_sac or "")
        if len(sac) >= 4 and category in _SPECIFIC_CATEGORIES and not sac.startswith(
            _RISKY_SAC_PREFIXES
        ):
            return ""  # the code printed on the bill already says what it is
        return None
    return None


def settle_questions(
    draft: PurchaseBillDraft,
    questions: Sequence[ReconciliationException],
    *,
    category: ExpenseCategory,
    blocked_itc: Decimal,
    claims_credit: bool,
    is_foreign_software: bool = False,
) -> tuple[list[ReconciliationException], str]:
    """Return the questions that are left, and why the bill can be booked when none are."""
    if (
        not draft.autopilot
        or draft.founder_approved
        or draft.held_by_founder
        or draft.confidence < MIN_CONFIDENCE
        or any(one.severity == SafeEndState.HARD_INTEGRITY_BLOCK for one in questions)
    ):
        return list(questions), ""
    left: list[ReconciliationException] = []
    reasons: list[str] = []
    for question in questions:
        reason = _answer(
            question,
            draft,
            category=category,
            blocked_itc=blocked_itc,
            claims_credit=claims_credit,
            is_foreign_software=is_foreign_software,
        )
        if reason is None:
            left.append(question)
        elif reason and reason not in reasons:
            reasons.append(reason)
    return left, " ".join(reasons)


def _code_note(draft: PurchaseBillDraft) -> str:
    """Which details Lemon had misread and took from the QR code."""
    names = {
        INVOICE_DATE: "the date",
        INVOICE_NO: "the bill number",
        TOTAL: "the total",
        VENDOR_GSTIN: "the supplier's GST number",
    }
    corrected = [name for detail, name in names.items() if detail in draft.qr_corrected]
    if not corrected:
        return ""
    *first, last = corrected
    return f" Lemon took {', '.join(first)}{' and ' if first else ''}{last} from it."


def plain_reason(draft: PurchaseBillDraft, *, gst_credit: Decimal) -> str:
    """Why a bill without any open question was booked."""
    if draft.details_confirmed and draft.qr_details:
        return (
            "The amounts add up, and the e-invoice QR code on the bill shows the same date, "
            "number and total." + _code_note(draft)
        )
    if draft.details_confirmed:
        return "The amounts add up, and the date, bill number and total were checked twice."
    if draft.second_reading == "agreed":
        return "Read twice, and both readings agree. The amounts add up."
    if _known(draft):
        return "A supplier you approved before. The amounts add up."
    if gst_credit > ZERO:
        return "Valid GST number, and the amounts add up."
    return "The amounts add up. There is no GST credit on it."


def number_note(draft: PurchaseBillDraft) -> str:
    """What Lemon says when it used a known number, or nothing."""
    if not draft.gstin_as_read:
        return ""
    return (
        "The supplier's GST number was hard to read, so Lemon used "
        f"{draft.vendor_gstin} from their other bills."
    )
