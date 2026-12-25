"""How well Lemon reads bills: what the founder corrected, and one question a week.

A correction says that a reading was wrong. A bill that nobody corrected says nothing, because a
mistake can sit in the books unseen. So Lemon now and then asks "Is this bill right?" about one
bill that it booked by itself, picked by chance. Only those answers count for the score.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import date, timedelta
from hashlib import sha256

from src.engine.gst import _q
from src.engine.vendor_memory import compact_vendor_token
from src.ingest.document_gate import NOT_READ_MODES
from src.schemas import (
    PurchaseBillDraft,
    PurchaseBillSource,
    ReadingRecord,
    SafeEndState,
    StoredPurchaseBill,
)

# What Lemon reads on a bill. What a bill is for is the founder's choice, so it is not in here.
DATE, NUMBER, SUPPLIER, GST_NUMBER, AMOUNTS = (
    "date",
    "bill number",
    "supplier name",
    "GST number",
    "amounts",
)
COMPARED_RIGHT = "right"
COMPARED_WRONG = "wrong"
SKIPPED = "skipped"

_BILLS_PER_QUESTION = 10  # at most one bill in ten is asked about
_DAYS_BACK = 60  # an older bill is not worth looking for
_NOT_READ_SOURCES = frozenset({PurchaseBillSource.MANUAL_ENTRY, PurchaseBillSource.SAMPLE_PACK})


def _details(draft: PurchaseBillDraft) -> dict[str, str]:
    """Each detail as it is saved on the bill."""
    currency = (draft.currency or "INR").strip().upper() or "INR"
    # The rupees of a foreign bill come from the exchange rate, not from the page.
    amounts = (
        (draft.taxable_value, draft.cgst, draft.sgst, draft.igst)
        + (draft.other_charges, draft.round_off, draft.total_amount)
        if currency == "INR"
        else (draft.usd_amount,)
    )
    return {
        DATE: draft.invoice_date.isoformat() if draft.invoice_date else "",
        NUMBER: draft.invoice_no.strip(),
        SUPPLIER: draft.vendor_name.strip(),
        GST_NUMBER: draft.vendor_gstin.strip(),
        AMOUNTS: " ".join([currency, *(str(_q(amount)) for amount in amounts)]),
    }


def _is_same(detail: str, one: str, two: str) -> bool:
    """True when only spaces, capitals or words such as "Pvt Ltd" differ."""
    if detail == SUPPLIER:
        return (compact_vendor_token(one) or one) == (compact_vendor_token(two) or two)
    return "".join(one.split()).upper() == "".join(two.split()).upper()


def was_read(draft: PurchaseBillDraft) -> bool:
    """True when Lemon read the bill. False for one that was typed in or could not be read."""
    return draft.source not in _NOT_READ_SOURCES and draft.extractor_mode not in NOT_READ_MODES


def corrected_details(before: PurchaseBillDraft, after: PurchaseBillDraft) -> dict[str, str]:
    """Every detail the founder corrected so far, each with what Lemon had read.

    Typing the old value back takes the correction away again.
    """
    if not was_read(before):
        return {}
    had, has = _details(before), _details(after)
    read = {**had, **before.corrected}
    return {
        detail: read[detail] for detail in had if not _is_same(detail, read[detail], has[detail])
    }


def _booked_by_itself(bill: StoredPurchaseBill) -> bool:
    return (
        bill.result.safe_end_state is SafeEndState.AUTO_VERIFIED
        and bool(bill.result.auto_booked_reason)
        and not bill.draft.founder_approved
        and was_read(bill.draft)
    )


def bill_to_compare(
    bills: Iterable[StoredPurchaseBill], *, today: date
) -> StoredPurchaseBill | None:
    """The one bill to ask about this week, or None.

    It stays the same all week, and it is none that came in this week. So the question does not
    change while you are adding bills.
    """
    monday = today - timedelta(days=today.weekday())
    booked = []
    asked = 0
    for bill in bills:
        draft = bill.draft
        if draft.compared:
            asked += 1
            if draft.compared_on is not None and draft.compared_on >= monday:
                return None
        if _booked_by_itself(bill):
            booked.append(bill)
    if len(booked) < (asked + 1) * _BILLS_PER_QUESTION:
        return None
    first_day = monday - timedelta(days=_DAYS_BACK)
    open_to_ask = [
        bill
        for bill in booked
        if bill.has_document
        and not bill.draft.compared
        and not bill.draft.corrected
        and bill.draft.received_on is not None
        and first_day <= bill.draft.received_on < monday
    ]
    # A bill that AI read can be wrong in more ways than one with the words in the file.
    by_ai = [bill for bill in open_to_ask if bill.draft.extractor_mode.startswith("live_")]
    return min(
        by_ai or open_to_ask,
        key=lambda bill: sha256(f"{monday} {bill.bill_id}".encode()).hexdigest(),
        default=None,
    )


def reading_record(drafts: Iterable[PurchaseBillDraft]) -> ReadingRecord:
    """The score, and what was corrected, over all saved bills."""
    read = [draft for draft in drafts if was_read(draft)]
    compared = [draft for draft in read if draft.compared in {COMPARED_RIGHT, COMPARED_WRONG}]
    corrected = [draft for draft in read if draft.corrected]
    return ReadingRecord(
        bills_read=len(read),
        bills_corrected=len(corrected),
        corrected=dict(Counter(detail for draft in corrected for detail in draft.corrected)),
        bills_compared=len(compared),
        # A bill that was found wrong after "Yes, it is right" counts as wrong.
        compared_right=sum(
            draft.compared == COMPARED_RIGHT and not draft.corrected for draft in compared
        ),
    )
