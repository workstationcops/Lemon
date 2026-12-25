"""Deterministic GSTR-2B ITC Leak Detector & Rule 36(4) Matcher.

Pure symbolic Decimal engine (zero AI/HTTP imports, zero floats).
Enforces:
- Recipient GSTIN & supplier Mod-36 GSTIN verification (hard_integrity_block on mismatch)
- Pre-verification of PurchaseBillDraft inputs through purchase_bills engine
- Exact + relaxed (delimiter/zero-normalized) matching strictly within same supplier GSTIN
- Sec 17(5) ITC blocking even when GSTR-2B portal shows itcavl='Y' (Table 4(D)(1))
- Rule 36(4) safe ITC cap (min of Books and GSTR-2B) + tax-head mismatch detection
- CDNR Credit/Debit Note ITC adjustment & Table 4(B) net reversal calculation
- 1-click WhatsApp vendor nudge generator (wa.me URLs + plain-English copy)
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from src.engine.gst import VALID_STATE_CODES, _is_safe_decimal, _q, validate_gstin
from src.engine.purchase_bills import reconcile_purchase_bill_batch
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    GSTR2BDateQuestion,
    GSTR2BDocument,
    GSTR2BInvoice,
    GSTR2BMatchItem,
    GSTR2BMatchStatus,
    GSTR2BReconResult,
    GSTR2BTaxHeads,
    MAX_SAFE_MONEY,
    PurchaseBillDraft,
    PurchaseBillResult,
    PurchaseBillSource,
    ReconciliationException,
    ReverseChargeKind,
    SafeEndState,
    TriageBucket,
    VendorWhatsAppNudge,
)

ZERO = Decimal("0.00")
TOLERANCE_INR = Decimal("1.00")


def _norm_exact_inv(raw: str) -> str:
    return raw.strip().upper()


def _norm_relaxed_inv(raw: str) -> str:
    tokens = re.findall(r"[A-Z]+|[0-9]+", raw.strip().upper())
    normalized = [tok.lstrip("0") or "0" if tok.isdigit() else tok for tok in tokens]
    return "-".join(normalized)


def _financial_year(day: date) -> int:
    return day.year if day.month >= 4 else day.year - 1


NEARBY_DAYS = 31


def may_be_same_bill(one: date | None, two: date | None) -> bool:
    """Whether two papers with the same number and supplier can be one bill, by their dates.

    A supplier may start its numbers again every financial year (CGST Rule 46), so last year's
    bill 12 is not this year's bill 12. Around 31 March the dates of one bill can still fall in
    two years, when one of them is a few days off.
    """
    if one is None or two is None:
        return True
    return _financial_year(one) == _financial_year(two) or abs((one - two).days) <= NEARBY_DAYS


class ReportedInvoices:
    """The invoices that suppliers reported, found by supplier, number and year."""

    def __init__(self, rows: Iterable[tuple[str, str, date | None]] = ()) -> None:
        self._days: dict[tuple[str, str], list[date | None]] = {}
        for row in rows:
            self.add(*row)

    @staticmethod
    def _key(supplier_gstin: str, invoice_no: str) -> tuple[str, str]:
        return supplier_gstin.strip().upper(), _norm_relaxed_inv(invoice_no)

    def add(self, supplier_gstin: str, invoice_no: str, day: date | None) -> None:
        if supplier_gstin.strip() and invoice_no.strip():
            self._days.setdefault(self._key(supplier_gstin, invoice_no), []).append(day)

    def has(self, supplier_gstin: str, invoice_no: str, day: date | None) -> bool:
        days = self._days.get(self._key(supplier_gstin, invoice_no), [])
        return any(may_be_same_bill(day, one) for one in days)


def _date_is_sure(draft: PurchaseBillDraft) -> bool:
    """Lemon saw this date on the page itself. A typed date or one only an AI read is not sure."""
    return draft.details_confirmed or (
        draft.extractor_mode.startswith("deterministic_")
        and draft.source != PurchaseBillSource.MANUAL_ENTRY
        and draft.confidence >= Decimal("0.90")
    )


def _number_key(bill: PurchaseBillResult) -> tuple[str, str]:
    return bill.vendor_gstin.strip().upper(), _norm_relaxed_inv(bill.invoice_no)


def _inv_tax(inv: GSTR2BInvoice) -> Decimal:
    return _q(inv.cgst + inv.sgst + inv.igst + inv.cess)


def _bill_return_period(dt: date | None) -> str:
    if dt is None:
        return ""
    return f"{dt.month:02d}{dt.year:04d}"


def _is_valid_mmyyyy(raw: str) -> bool:
    cleaned = raw.strip()
    if len(cleaned) != 6 or not cleaned.isdigit():
        return False
    month = int(cleaned[:2])
    year = int(cleaned[2:])
    return 1 <= month <= 12 and 2017 <= year <= 2100


_FULL_MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def month_year_label(mmyyyy: str) -> str:
    """Return a plain full month label like 'December 2026' (never MMYYYY text)."""
    if not _is_valid_mmyyyy(mmyyyy):
        return mmyyyy
    month = int(mmyyyy[:2])
    year = int(mmyyyy[2:])
    return f"{_FULL_MONTH_NAMES[month - 1]} {year}"


def _month_year_label(mmyyyy: str) -> str:
    return month_year_label(mmyyyy)


def _period_end_date(mmyyyy: str) -> date | None:
    if not _is_valid_mmyyyy(mmyyyy):
        return None
    month = int(mmyyyy[:2])
    year = int(mmyyyy[2:])
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, last_day)


def _sec_16_4_deadline(invoice_date: date) -> date:
    """Sec 16(4) CGST Act deadline: 30 November following the end of the invoice FY."""
    fy_end_year = invoice_date.year + 1 if invoice_date.month >= 4 else invoice_date.year
    return date(fy_end_year, 11, 30)


def _add_ex(
    exceptions: list[ReconciliationException],
    *,
    code: str,
    severity: SafeEndState,
    bucket: TriageBucket,
    amount_diff: Decimal,
    narration: str,
    ref: str,
    metadata: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {"ref": ref}
    if metadata:
        payload.update(metadata)
    exceptions.append(
        ReconciliationException(
            source="gstr2b",
            code=code,
            severity=severity,
            bucket=bucket,
            amount_diff=_q(amount_diff),
            narration=narration,
            metadata=payload,
        )
    )


def _build_whatsapp_nudge(
    *,
    vendor_name: str,
    vendor_gstin: str,
    invoice_no: str,
    invoice_date: date | None,
    issue_status: GSTR2BMatchStatus,
    stuck_itc: Decimal,
    brand_gstin: str,
    books_tax: Decimal,
    g2b_tax: Decimal,
    detail_note: str = "",
) -> VendorWhatsAppNudge:
    dt_str = invoice_date.isoformat() if invoice_date else "recent date"
    brand_ref = f" (our GSTIN: {brand_gstin})" if brand_gstin else ""
    if issue_status == GSTR2BMatchStatus.MISSING_IN_2B:
        msg = (
            f"Hi {vendor_name} team, your GST invoice {invoice_no} (dated {dt_str}) is missing "
            f"from our GSTR-2B{brand_ref}. Rs {stuck_itc} of our GST credit is currently blocked. "
            "Could you please file/upload this invoice in your GSTR-1 / IFF at the earliest?"
        )
    else:
        reason = detail_note or (
            f"our books show Rs {books_tax} GST while GSTR-2B reflects Rs {g2b_tax} GST"
        )
        msg = (
            f"Hi {vendor_name} team, for GST invoice {invoice_no} (dated {dt_str}){brand_ref}, "
            f"{reason}. Rs {stuck_itc} of GST credit is stuck — please check and amend via "
            "GSTR-1A / next return."
        )
    wa_url = f"https://wa.me/?text={quote(msg, safe='')}"
    return VendorWhatsAppNudge(
        vendor_name=vendor_name,
        vendor_gstin=vendor_gstin,
        invoice_no=invoice_no,
        invoice_date=invoice_date,
        issue_status=issue_status,
        stuck_itc=_q(stuck_itc),
        whatsapp_message=msg,
        wa_me_url=wa_url,
    )


def _plain_day(day: date) -> str:
    return f"{day.day} {day:%b %Y}"


def _date_questions(
    bills: Sequence[PurchaseBillResult],
    drafts: Mapping[str, PurchaseBillDraft],
    *,
    invoices: Sequence[GSTR2BInvoice],
    credit_notes: Sequence[GSTR2BInvoice],
    is_same_amount: Callable[[PurchaseBillResult, GSTR2BInvoice], bool],
    is_filed_for_another: Callable[[PurchaseBillResult, GSTR2BInvoice], bool],
) -> tuple[GSTR2BDateQuestion, ...]:
    """The booked bills whose date the founder has to compare with the bill.

    The supplier can be wrong as well, so Lemon never takes the other date by itself. It does not
    ask when it saw its own date on the page and both dates are in one month: nothing changes then.
    """
    booked_days = {(*_number_key(bill), bill.invoice_date) for bill in bills}
    questions: list[GSTR2BDateQuestion] = []
    for bill in bills:
        draft = drafts.get(bill.bill_id)
        mine = bill.invoice_date
        gstin, number = _number_key(bill)
        if draft is None or mine is None or not gstin or not number or not bill.posted_to_ledger:
            continue
        records = [
            record
            for record in (credit_notes if bill.is_credit_note else invoices)
            if record.supplier_gstin.strip().upper() == gstin
            and number
            in {_norm_relaxed_inv(record.invoice_no), _norm_relaxed_inv(record.original_doc_no)}
        ]
        if any(mine in {record.invoice_date, record.original_doc_date} for record in records):
            continue
        is_sure = _date_is_sure(draft)
        for record in records:
            filed = record.invoice_date
            if (
                filed is None
                or filed == draft.gst_record_date  # the founder compared this one already
                or (gstin, number, filed) in booked_days  # the record of another bill
            ):
                continue
            if _financial_year(mine) == _financial_year(filed):
                is_open = not is_sure or (mine.year, mine.month) != (filed.year, filed.month)
            else:
                # Another year is another bill, unless the year itself may have been misread.
                is_open = (
                    is_same_amount(bill, record)
                    and not is_filed_for_another(bill, record)
                    and (not is_sure or may_be_same_bill(mine, filed))
                )
            if is_open:
                questions.append(
                    GSTR2BDateQuestion(
                        bill_id=bill.bill_id,
                        vendor_name=bill.vendor_name.strip() or record.supplier_name or gstin,
                        invoice_no=bill.invoice_no,
                        books_date=mine,
                        filed_date=filed,
                        gst=_q(abs(bill.cgst + bill.sgst + bill.igst)),
                    )
                )
                break
    return tuple(questions)


def reconcile_gstr2b(
    gstr2b_doc: GSTR2BDocument,
    bills: list[PurchaseBillDraft] | list[PurchaseBillResult],
    *,
    brand_state: str = "MH",
    brand_gstin: str = "",
    booking_date: date | None = None,
    carry_forward_bill_ids: set[str] | frozenset[str] | None = None,
    scope_to_return_period: bool = True,
) -> GSTR2BReconResult:
    """Reconcile verified purchase bills against GSTN GSTR-2B JSON and generate CA/WhatsApp actions."""
    norm_brand_state = normalize_state_code(brand_state)
    norm_brand_gstin = brand_gstin.strip().upper()
    doc_gstin = gstr2b_doc.recipient_gstin.strip().upper()
    exceptions: list[ReconciliationException] = []

    if norm_brand_state not in VALID_STATE_CODES:
        _add_ex(
            exceptions,
            code="INVALID_BRAND_STATE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=f"Your brand GST state '{brand_state}' is not a valid Indian state code.",
            ref=brand_state,
        )

    if norm_brand_gstin and not validate_gstin(norm_brand_gstin).valid:
        _add_ex(
            exceptions,
            code="INVALID_BRAND_GSTIN",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=(
                f"Your own GST number {norm_brand_gstin} is not right. Correct it in Setup, under "
                "Your Business."
            ),
            ref=norm_brand_gstin,
        )

    for err in gstr2b_doc.parse_errors:
        _add_ex(
            exceptions,
            code="GSTR2B_PARSE_ERROR",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=err,
            ref="gstr2b_json",
        )

    if doc_gstin:
        if not validate_gstin(doc_gstin).valid:
            _add_ex(
                exceptions,
                code="INVALID_RECIPIENT_GSTIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=(
                    f"The GST number in this GSTR-2B file ({doc_gstin}) is not right. Download the "
                    "file from the GST portal again."
                ),
                ref=doc_gstin,
            )
        elif norm_brand_gstin and doc_gstin != norm_brand_gstin:
            _add_ex(
                exceptions,
                code="RECIPIENT_GSTIN_MISMATCH",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=(
                    f"This GST credit file (GSTR-2B) belongs to GST number {doc_gstin}, but your "
                    f"brand uses {norm_brand_gstin}. Download the file of your own number."
                ),
                ref=doc_gstin,
            )

    # Validate supplier GSTINs & numeric bounds on all GSTR-2B B2B and CDNR rows
    all_2b_rows = list(gstr2b_doc.invoices) + list(gstr2b_doc.credit_debit_notes)
    for idx, g2b in enumerate(all_2b_rows):
        ctin = g2b.supplier_gstin.strip().upper()
        if not ctin or not validate_gstin(ctin).valid:
            _add_ex(
                exceptions,
                code="INVALID_2B_SUPPLIER_GSTIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=_inv_tax(g2b),
                narration=(
                    f"GSTR-2B row {idx + 1} has invalid supplier GSTIN '{ctin or 'BLANK'}' "
                    f"on invoice '{g2b.invoice_no}'."
                ),
                ref=g2b.invoice_no or ctin,
            )
        for val in (g2b.taxable_value, g2b.cgst, g2b.sgst, g2b.igst, g2b.cess, g2b.invoice_total):
            if not _is_safe_decimal(val, MAX_SAFE_MONEY) or val < ZERO:
                _add_ex(
                    exceptions,
                    code="INVALID_2B_AMOUNT",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"GSTR-2B invoice '{g2b.invoice_no}' has invalid or negative amount.",
                    ref=g2b.invoice_no,
                )
        if g2b.cgst != g2b.sgst:
            _add_ex(
                exceptions,
                code="INVALID_2B_CGST_SGST_MISMATCH",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=abs(g2b.cgst - g2b.sgst),
                narration=(
                    f"GSTR-2B invoice '{g2b.invoice_no}' has mismatched CGST (Rs {g2b.cgst}) "
                    f"!= SGST (Rs {g2b.sgst})."
                ),
                ref=g2b.invoice_no,
            )
        if g2b.igst > ZERO and (g2b.cgst > ZERO or g2b.sgst > ZERO):
            _add_ex(
                exceptions,
                code="INVALID_2B_MIXED_TAX_HEADS",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=g2b.igst + g2b.cgst + g2b.sgst,
                narration=(
                    f"GSTR-2B invoice '{g2b.invoice_no}' mixes IGST with CGST/SGST."
                ),
                ref=g2b.invoice_no,
            )

    # Validate Import of Goods BOEs (impg / impgsez) -> Table 4(A)(1) / 4(D)(1)
    for idx, boe in enumerate(gstr2b_doc.imports):
        ctin = boe.supplier_gstin.strip().upper()
        if not boe.invoice_no.strip():
            _add_ex(
                exceptions,
                code="INVALID_2B_BOE_NUMBER",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=_inv_tax(boe),
                narration=(
                    f"GSTR-2B import row {idx + 1} ({boe.section}) is missing a Bill of Entry "
                    "number (boenum)."
                ),
                ref=boe.invoice_no or f"import-{idx + 1}",
            )
        if ctin and not validate_gstin(ctin).valid:
            _add_ex(
                exceptions,
                code="INVALID_2B_SUPPLIER_GSTIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=_inv_tax(boe),
                narration=(
                    f"GSTR-2B import BOE '{boe.invoice_no}' has invalid supplier GSTIN "
                    f"'{ctin}'."
                ),
                ref=boe.invoice_no or ctin,
            )
        if boe.cgst != ZERO or boe.sgst != ZERO:
            _add_ex(
                exceptions,
                code="INVALID_2B_IMPORT_TAX_HEAD",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=boe.cgst + boe.sgst,
                narration=(
                    f"GSTR-2B import BOE '{boe.invoice_no}' carries non-zero CGST "
                    f"(Rs {boe.cgst}) / SGST (Rs {boe.sgst}); imports can only carry IGST/cess."
                ),
                ref=boe.invoice_no or boe.section,
            )
        for val in (boe.taxable_value, boe.cgst, boe.sgst, boe.igst, boe.cess, boe.invoice_total):
            if not _is_safe_decimal(val, MAX_SAFE_MONEY) or val < ZERO:
                _add_ex(
                    exceptions,
                    code="INVALID_2B_AMOUNT",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"GSTR-2B import BOE '{boe.invoice_no}' has invalid or negative amount.",
                    ref=boe.invoice_no,
                )

    # Validate ISD credit rows (isd / isda) -> Table 4(A)(4) / 4(B) / 4(D)(1)
    for idx, doc in enumerate(gstr2b_doc.isd_credits):
        ctin = doc.supplier_gstin.strip().upper()
        if not ctin or not validate_gstin(ctin).valid:
            _add_ex(
                exceptions,
                code="INVALID_2B_SUPPLIER_GSTIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=_inv_tax(doc),
                narration=(
                    f"GSTR-2B ISD row {idx + 1} has invalid supplier GSTIN "
                    f"'{ctin or 'BLANK'}' on document '{doc.invoice_no}'."
                ),
                ref=doc.invoice_no or ctin,
            )
        for val in (doc.taxable_value, doc.cgst, doc.sgst, doc.igst, doc.cess, doc.invoice_total):
            if not _is_safe_decimal(val, MAX_SAFE_MONEY) or val < ZERO:
                _add_ex(
                    exceptions,
                    code="INVALID_2B_AMOUNT",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"GSTR-2B ISD document '{doc.invoice_no}' has invalid or negative amount.",
                    ref=doc.invoice_no,
                )
        if doc.cgst != doc.sgst:
            _add_ex(
                exceptions,
                code="INVALID_2B_CGST_SGST_MISMATCH",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=abs(doc.cgst - doc.sgst),
                narration=(
                    f"GSTR-2B ISD document '{doc.invoice_no}' has mismatched CGST "
                    f"(Rs {doc.cgst}) != SGST (Rs {doc.sgst})."
                ),
                ref=doc.invoice_no,
            )

    # Pre-verify PurchaseBillDraft inputs deterministically
    verified_bills: list[PurchaseBillResult]
    choice_by_bill_id: dict[str, dict[str, str]] = {}
    draft_by_bill_id: dict[str, PurchaseBillDraft] = {}
    if not bills:
        verified_bills = []
    elif isinstance(bills[0], PurchaseBillDraft):
        draft_list = [b for b in bills if isinstance(b, PurchaseBillDraft)]
        choice_by_bill_id = {
            b.bill_id: dict(b.credit_choice) for b in draft_list if b.bill_id
        }
        draft_by_bill_id = {b.bill_id: b for b in draft_list}
        batch = reconcile_purchase_bill_batch(
            draft_list,
            brand_state=brand_state,
            brand_gstin=norm_brand_gstin,
            booking_date=booking_date,
        )
        verified_bills = list(batch.bills)
    else:
        verified_bills = [b for b in bills if isinstance(b, PurchaseBillResult)]
        for b in verified_bills:
            extra_choice = getattr(b, "credit_choice", None)
            if isinstance(extra_choice, dict) and extra_choice:
                choice_by_bill_id[b.bill_id] = dict(extra_choice)

    # Early exit if GSTR-2B itself failed hard structural validation
    if any(e.severity == SafeEndState.HARD_INTEGRITY_BLOCK for e in exceptions):
        return GSTR2BReconResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            recipient_gstin=doc_gstin or norm_brand_gstin,
            return_period=gstr2b_doc.return_period,
            total_books_bills=len(verified_bills),
            total_2b_invoices=len(gstr2b_doc.invoices),
            exceptions=tuple(exceptions),
            plain_english_summary=f"Blocked: {exceptions[0].narration}",
            itcsumm_present=gstr2b_doc.itcsumm.present,
            itcsumm_verified=gstr2b_doc.itcsumm.verified,
            section_counts=dict(gstr2b_doc.section_counts),
        )

    # 0. Paisa-exact data.itcsumm cross-verification -> Bucket C needs_review
    if gstr2b_doc.itcsumm.present and not gstr2b_doc.itcsumm.verified:
        mismatches = gstr2b_doc.itcsumm.mismatches
        leaf_totals: dict[tuple[str, ...], Decimal] = {}
        group_totals: dict[tuple[str, ...], Decimal] = {}
        for mismatch in mismatches:
            parts = mismatch.path.split(".")
            abs_diff = abs(mismatch.diff)
            if len(parts) >= 5:
                key = tuple(parts[:3])
                leaf_totals[key] = leaf_totals.get(key, ZERO) + abs_diff
            elif len(parts) == 4:
                key = tuple(parts[:3])
                group_totals[key] = group_totals.get(key, ZERO) + abs_diff
            else:
                key = ("itcsumm", "flat")
                group_totals[key] = group_totals.get(key, ZERO) + abs_diff
        discrepancy = ZERO
        for key in set(leaf_totals) | set(group_totals):
            if key in leaf_totals:
                discrepancy += leaf_totals[key]
            else:
                discrepancy += group_totals[key]
        if discrepancy <= ZERO:
            for mismatch in mismatches:
                discrepancy += abs(mismatch.diff)
        if discrepancy <= ZERO:
            audit = gstr2b_doc.itcsumm
            for reported_heads, parsed_heads in (
                (audit.reported_available_totals, audit.parsed_available_totals),
                (audit.reported_unavailable_totals, audit.parsed_unavailable_totals),
            ):
                discrepancy += (
                    abs(reported_heads.igst - parsed_heads.igst)
                    + abs(reported_heads.cgst - parsed_heads.cgst)
                    + abs(reported_heads.sgst - parsed_heads.sgst)
                    + abs(reported_heads.cess - parsed_heads.cess)
                )
        discrepancy = _q(discrepancy)
        mismatch_details = "; ".join(
            f"{m.path}: reported Rs {m.reported} vs parsed Rs {m.parsed}"
            for m in mismatches
        )
        if not mismatch_details:
            mismatch_details = "itcsumm summary could not be verified against docdata."
        _add_ex(
            exceptions,
            code="GSTR2B_SUMMARY_MISMATCH",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=discrepancy,
            narration=(
                "The totals in your GST credit file (GSTR-2B) differ from its invoices by "
                f"Rs {discrepancy}. Download the file again, or ask your CA. "
                f"Details: {mismatch_details}"
            ),
            ref="itcsumm",
            metadata={
                "mismatches": [
                    {
                        "path": m.path,
                        "reported": str(m.reported),
                        "parsed": str(m.parsed),
                        "diff": str(m.diff),
                    }
                    for m in mismatches
                ]
            },
        )

    # 0b. Unknown non-empty docdata sections -> Bucket C needs_review
    if gstr2b_doc.unknown_sections:
        unknown_list = list(gstr2b_doc.unknown_sections)
        _add_ex(
            exceptions,
            code="GSTR2B_UNKNOWN_SECTION",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                "Your GST credit file (GSTR-2B) has a part that Lemon cannot read: "
                f"{', '.join(unknown_list)}. Ask your CA to check it before filing."
            ),
            ref=",".join(unknown_list),
            metadata={"sections": unknown_list},
        )

    # Index GSTR-2B B2B invoices by exact and relaxed key within same supplier GSTIN
    exact_index: dict[tuple[str, str], list[int]] = {}
    relaxed_index: dict[tuple[str, str], list[int]] = {}
    seen_2b_keys: set[tuple[str, str, int]] = set()
    duplicate_2b_indices: set[int] = set()

    for idx, inv in enumerate(gstr2b_doc.invoices):
        ctin = inv.supplier_gstin.strip().upper()
        ex_key = (ctin, _norm_exact_inv(inv.invoice_no))
        # The same number in another financial year is another invoice.
        year_key = (*ex_key, _financial_year(inv.invoice_date) if inv.invoice_date else 0)
        if year_key in seen_2b_keys:
            duplicate_2b_indices.add(idx)
            _add_ex(
                exceptions,
                code="DUPLICATE_GSTR2B_INVOICE",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=_inv_tax(inv),
                narration=(
                    f"Invoice {inv.invoice_no} from {inv.supplier_name or ctin} is twice in your "
                    "GST credit file (GSTR-2B). Lemon counts it once. Ask the supplier which "
                    "one is right."
                ),
                ref=inv.invoice_no,
            )
            continue
        seen_2b_keys.add(year_key)
        exact_index.setdefault(ex_key, []).append(idx)
        rx_key = (ctin, _norm_relaxed_inv(inv.invoice_no))
        relaxed_index.setdefault(rx_key, []).append(idx)
        if inv.is_amendment and inv.original_doc_no:
            orig_ex_key = (ctin, _norm_exact_inv(inv.original_doc_no))
            if orig_ex_key != ex_key:
                exact_index.setdefault(orig_ex_key, []).append(idx)
            orig_rx_key = (ctin, _norm_relaxed_inv(inv.original_doc_no))
            if orig_rx_key != rx_key:
                relaxed_index.setdefault(orig_rx_key, []).append(idx)

    consumed_2b: set[int] = set()
    items: list[GSTR2BMatchItem] = []
    nudges: list[VendorWhatsAppNudge] = []
    credit_choice_notes: list[str] = []

    matched_cnt = 0
    mismatch_cnt = 0
    missing_cnt = 0
    ineligible_cnt = 0
    only_2b_cnt = 0
    rcm_cnt = 0

    rcm_4a3 = ZERO
    rcm_4a2 = ZERO
    import_4a1 = ZERO
    isd_4a4 = ZERO
    at_risk_total = ZERO
    ineligible_4d1 = ZERO
    only_2b_total = ZERO
    import_goods_count = 0
    isd_credit_count = 0

    _HEAD_KEYS = ("igst", "cgst", "sgst", "cess")

    def _zero_heads() -> dict[str, Decimal]:
        return {"igst": ZERO, "cgst": ZERO, "sgst": ZERO, "cess": ZERO}

    def _heads_from_inv(inv: GSTR2BInvoice) -> dict[str, Decimal]:
        return {
            "igst": _q(inv.igst),
            "cgst": _q(inv.cgst),
            "sgst": _q(inv.sgst),
            "cess": _q(inv.cess),
        }

    def _heads_from_bill(bill: PurchaseBillResult) -> dict[str, Decimal]:
        return {
            "igst": _q(bill.igst),
            "cgst": _q(bill.cgst),
            "sgst": _q(bill.sgst),
            "cess": ZERO,
        }

    def _add_heads(
        bucket: dict[str, Decimal],
        vector: dict[str, Decimal],
        *,
        sign: Decimal = Decimal("1"),
        target_total: Decimal | None = None,
    ) -> None:
        added: dict[str, Decimal] = {}
        for key in _HEAD_KEYS:
            delta = _q(sign * vector.get(key, ZERO))
            bucket[key] = _q(bucket[key] + delta)
            added[key] = delta
        if target_total is not None:
            diff = _q(_q(target_total) - sum((added[k] for k in _HEAD_KEYS), ZERO))
            if diff != ZERO:
                bucket["igst"] = _q(bucket["igst"] + diff)

    def _sum_heads(bucket: dict[str, Decimal]) -> Decimal:
        return _q(sum((bucket[k] for k in _HEAD_KEYS), ZERO))

    heads_4a1 = _zero_heads()
    heads_4a3 = _zero_heads()
    heads_4a2 = _zero_heads()
    heads_4a4 = _zero_heads()
    heads_4a5 = _zero_heads()
    heads_4b = _zero_heads()
    heads_4b1 = _zero_heads()
    heads_4d1 = _zero_heads()

    def _clamp_heads_to_4b(bucket: dict[str, Decimal]) -> Decimal:
        overflow = ZERO
        for key in _HEAD_KEYS:
            if bucket[key] < ZERO:
                amt = _q(-bucket[key])
                heads_4b[key] = _q(heads_4b[key] + amt)
                bucket[key] = ZERO
                overflow = _q(overflow + amt)
        return overflow

    def _heads_model(bucket: dict[str, Decimal]) -> GSTR2BTaxHeads:
        return GSTR2BTaxHeads(
            igst=_q(bucket["igst"]),
            cgst=_q(bucket["cgst"]),
            sgst=_q(bucket["sgst"]),
            cess=_q(bucket["cess"]),
        )

    numbers_by_year = {
        (*_number_key(bill), _financial_year(bill.invoice_date))
        for bill in verified_bills
        if bill.invoice_date is not None and not bill.is_credit_note
    }

    def _same_amounts(bill: PurchaseBillResult, inv: GSTR2BInvoice) -> bool:
        return (
            abs(abs(bill.taxable_value) - inv.taxable_value) <= TOLERANCE_INR
            and abs(abs(bill.cgst + bill.sgst + bill.igst) - _inv_tax(inv)) <= TOLERANCE_INR
        )

    def _is_filed_for_another(bill: PurchaseBillResult, inv: GSTR2BInvoice) -> bool:
        """The books also hold the bill with this number of the year the record is from."""
        return (
            inv.invoice_date is not None
            and (*_number_key(bill), _financial_year(inv.invoice_date)) in numbers_by_year
        )

    def _is_record_of(bill: PurchaseBillResult, inv: GSTR2BInvoice) -> bool:
        """Whether a record with the number of this bill is really its record, by the dates."""
        mine = bill.invoice_date
        filed = [day for day in (inv.invoice_date, inv.original_doc_date) if day is not None]
        if mine is None or not filed:
            return True
        if any(_financial_year(day) == _financial_year(mine) for day in filed):
            return True
        return (
            any(may_be_same_bill(mine, day) for day in filed)
            and _same_amounts(bill, inv)
            and not _is_filed_for_another(bill, inv)
        )

    def _free_records(bill: PurchaseBillResult) -> list[int]:
        """The unused records of this bill: the exact number first, then the same date."""
        if not bill.vendor_gstin or not bill.invoice_no:
            return []
        exact = exact_index.get((bill.vendor_gstin, _norm_exact_inv(bill.invoice_no)), [])
        relaxed = relaxed_index.get((bill.vendor_gstin, _norm_relaxed_inv(bill.invoice_no)), [])
        free = [
            idx
            for idx in dict.fromkeys([*exact, *relaxed])
            if idx not in consumed_2b
            and idx not in duplicate_2b_indices
            and _is_record_of(bill, gstr2b_doc.invoices[idx])
        ]
        return sorted(
            free,
            key=lambda idx: (
                idx not in exact,
                gstr2b_doc.invoices[idx].invoice_date != bill.invoice_date,
            ),
        )

    def _pop_matching_2b(bill: PurchaseBillResult) -> int | None:
        for idx in _free_records(bill):
            consumed_2b.add(idx)
            return idx
        return None

    def _pop_matching_rcm_2b(bill: PurchaseBillResult) -> int | None:
        for idx in _free_records(bill):
            if gstr2b_doc.invoices[idx].reverse_charge:
                consumed_2b.add(idx)
                return idx
        return None

    doc_period = gstr2b_doc.return_period.strip()
    doc_period_end = _period_end_date(doc_period)
    deadline_reference_date = booking_date or doc_period_end
    carry_forward_set = frozenset(carry_forward_bill_ids or ())
    out_of_period_skipped = 0

    # Supplier credit notes are checked against the notes in the file (step 7), never against its
    # invoices. A page with hidden orders is not a bill, so none of its GST is at risk.
    booked_notes = [
        bill
        for bill in verified_bills
        if bill.is_credit_note and bill.posted_to_ledger and not bill.is_rcm
    ]
    not_invoices = {
        bill.bill_id
        for bill in verified_bills
        if (bill.is_credit_note and bill.safe_end_state != SafeEndState.HARD_INTEGRITY_BLOCK)
        or any(e.code == "TAMPERED_DOCUMENT" for e in bill.exceptions)
    }

    for bill in verified_bills:
        if any(e.code == "DUPLICATE_PURCHASE_BILL" for e in bill.exceptions):
            continue
        if bill.bill_id in not_invoices:
            continue

        bill_period = (
            _bill_return_period(bill.invoice_date) if bill.invoice_date is not None else ""
        )
        is_prior_period_bill = bool(
            _is_valid_mmyyyy(doc_period)
            and bill_period
            and bill_period != doc_period
        )
        if (
            scope_to_return_period
            and _is_valid_mmyyyy(doc_period)
            and bill.invoice_date is not None
        ):
            if (
                bill_period != doc_period
                and bill.bill_id not in carry_forward_set
                and not _free_records(bill)
            ):
                out_of_period_skipped += 1
                continue

        books_tax = _q(bill.cgst + bill.sgst + bill.igst)
        bill_choices = choice_by_bill_id.get(bill.bill_id, {})
        choice_for_period = bill_choices.get(doc_period, "") if doc_period else ""
        if not bill.is_rcm and choice_for_period in {
            "hold",
            "reject",
            "already_claimed",
        }:
            choice_idx = _pop_matching_2b(bill)
            choice_2b = (
                gstr2b_doc.invoices[choice_idx] if choice_idx is not None else None
            )
            choice_amt = _inv_tax(choice_2b) if choice_2b is not None else books_tax
            choice_vendor = (
                bill.vendor_name.strip()
                or (choice_2b.supplier_name if choice_2b is not None else "")
                or "Supplier"
            )
            choice_invoice = bill.invoice_no.strip() or bill.bill_id
            if choice_for_period == "hold":
                choice_suffix = "you put it on hold."
            elif choice_for_period == "reject":
                choice_suffix = "you rejected it."
            else:
                choice_suffix = "you claimed it in an earlier return."
            credit_choice_notes.append(
                f"Rs {format(_q(choice_amt), ',.2f')} GST from {choice_vendor}, "
                f"invoice {choice_invoice}, is left out: {choice_suffix}"
            )
            continue

        # Skip unregistered or Rs 0 GST domestic book bills BEFORE consuming GSTR-2B rows
        if (
            not bill.is_rcm
            and not bill.sec_17_5_blocked
            and bill.blocked_itc == ZERO
            and bill.safe_end_state != SafeEndState.HARD_INTEGRITY_BLOCK
            and (not bill.vendor_gstin_valid or books_tax == ZERO)
        ):
            continue

        # 1. Hard-blocked book bill is NEVER claimable (still consume matching GSTR-2B row so it isn't double-listed!)
        if bill.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
            blocked_idx = _pop_matching_2b(bill)
            blocked_2b = gstr2b_doc.invoices[blocked_idx] if blocked_idx is not None else None
            _add_ex(
                exceptions,
                code="BOOK_BILL_HARD_BLOCKED",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=books_tax,
                narration=(
                    f"Bill {bill.invoice_no or bill.bill_id} from "
                    f"{bill.vendor_name or 'an unknown supplier'} has an error. Correct it "
                    "before you file."
                ),
                ref=bill.bill_id,
            )
            at_risk_total += books_tax
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.VALUE_MISMATCH,
                    supplier_gstin=bill.vendor_gstin,
                    supplier_name=bill.vendor_name or bill.bill_id,
                    invoice_no=bill.invoice_no or bill.bill_id,
                    invoice_date=bill.invoice_date,
                    books_taxable=bill.taxable_value,
                    books_tax=books_tax,
                    gstr2b_taxable=blocked_2b.taxable_value if blocked_2b else ZERO,
                    gstr2b_tax=_inv_tax(blocked_2b) if blocked_2b else ZERO,
                    tax_variance=books_tax - (_inv_tax(blocked_2b) if blocked_2b else ZERO),
                    safe_claimable_itc=ZERO,
                    at_risk_itc=books_tax,
                    action_required="Fix blocked bill math or GSTIN in Purchase Bill Vault first.",
                    section=blocked_2b.section if blocked_2b is not None else "b2b",
                    gstr3b_table="4(A)(5)",
                )
            )
            mismatch_cnt += 1
            continue

        # 1b. Sec 16(4) time-bar: a stale prior-period bill cannot be newly claimed late.
        if (
            is_prior_period_bill
            and bill.invoice_date is not None
            and deadline_reference_date is not None
            and deadline_reference_date > _sec_16_4_deadline(bill.invoice_date)
        ):
            expired_idx = _pop_matching_2b(bill)
            expired_2b = (
                gstr2b_doc.invoices[expired_idx] if expired_idx is not None else None
            )
            at_risk_total += books_tax
            mismatch_cnt += 1
            deadline = _sec_16_4_deadline(bill.invoice_date)
            _add_ex(
                exceptions,
                code="SEC_16_4_ITC_TIME_BAR_EXPIRED",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=books_tax,
                narration=(
                    f"It is too late to claim the Rs {books_tax} GST credit of bill "
                    f"{bill.invoice_no or bill.bill_id} from {bill.vendor_name}. The last day was "
                    f"{deadline.day} {deadline:%b %Y} (Section 16(4))."
                ),
                ref=bill.bill_id,
            )
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.VALUE_MISMATCH,
                    supplier_gstin=bill.vendor_gstin,
                    supplier_name=bill.vendor_name or bill.bill_id,
                    invoice_no=bill.invoice_no or bill.bill_id,
                    invoice_date=bill.invoice_date,
                    books_taxable=bill.taxable_value,
                    books_tax=books_tax,
                    gstr2b_taxable=expired_2b.taxable_value if expired_2b else ZERO,
                    gstr2b_tax=_inv_tax(expired_2b) if expired_2b else ZERO,
                    tax_variance=books_tax,
                    safe_claimable_itc=ZERO,
                    at_risk_itc=books_tax,
                    action_required=(
                        f"Past Sec 16(4) deadline ({deadline.isoformat()}) — do NOT claim "
                        f"Rs {books_tax} ITC for this prior-period bill."
                    ),
                    section=expired_2b.section if expired_2b is not None else "b2b",
                    gstr3b_table="4(A)(5)",
                )
            )
            continue

        # 2. Reverse-charge bills settle in Table 3.1(d) & 4(A)(3), NOT supplier GSTR-2B
        if bill.is_rcm:
            rcm_cnt += 1
            rcm_2b_idx: int | None = None
            if bill.vendor_gstin.strip():
                rcm_2b_idx = _pop_matching_rcm_2b(bill)
            rcm_section = (
                gstr2b_doc.invoices[rcm_2b_idx].section if rcm_2b_idx is not None else "b2b"
            )
            rcm_igst = _q(bill.rcm_igst_payable)
            rcm_cgst = _q(bill.rcm_cgst_payable)
            rcm_sgst = _q(bill.rcm_sgst_payable)
            rcm_tax = _q(rcm_igst + rcm_cgst + rcm_sgst)
            is_legacy_or_import = bill.rcm_kind == ReverseChargeKind.NONE or (
                bill.rcm_kind == ReverseChargeKind.IMPORT_OF_SERVICES
            )
            rcm_table = "4(A)(2)" if is_legacy_or_import else "4(A)(3)"
            if is_legacy_or_import:
                supplier_gstin = "FOREIGN_SAAS"
                if bill.posted_to_ledger:
                    posted_action = (
                        f"Self-assessed 18% RCM IGST (Rs {rcm_igst}) paid in "
                        "Table 3.1(d) and claimed in Table 4(A)(2) — does not appear in GSTR-2B."
                    )
                else:
                    pending_narration = (
                        f"Confirm the exchange rate of bill {bill.invoice_no or bill.bill_id} "
                        f"from {bill.vendor_name}. You pay its GST yourself (reverse charge) and "
                        "can then claim it."
                    )
                    pending_action = (
                        "Approve Foreign SaaS FX rate in Bill Vault to claim in Table 4(A)(2)."
                    )
            else:
                supplier_gstin = bill.vendor_gstin.strip().upper() or "UNREGISTERED"
                posted_action = (
                    f"You pay this Rs {rcm_tax} GST yourself (reverse charge, Table 3.1(d)) "
                    "and claim it in Table 4(A)(3)."
                )
                pending_narration = (
                    f"Confirm bill {bill.invoice_no or bill.bill_id} from {bill.vendor_name}. "
                    "You pay its GST yourself (reverse charge) and can then claim it."
                )
                pending_action = pending_narration
            if bill.posted_to_ledger:
                _add_heads(
                    heads_4a2 if is_legacy_or_import else heads_4a3,
                    {
                        "igst": rcm_igst,
                        "cgst": rcm_cgst,
                        "sgst": rcm_sgst,
                        "cess": ZERO,
                    },
                )
                items.append(
                    GSTR2BMatchItem(
                        status=GSTR2BMatchStatus.RCM_SELF_ASSESSED,
                        supplier_gstin=supplier_gstin,
                        supplier_name=bill.vendor_name,
                        invoice_no=bill.invoice_no or bill.bill_id,
                        invoice_date=bill.invoice_date,
                        books_taxable=bill.taxable_value,
                        books_tax=rcm_tax,
                        safe_claimable_itc=ZERO,
                        action_required=posted_action,
                        section=rcm_section,
                        gstr3b_table=rcm_table,
                    )
                )
            else:
                at_risk_total += rcm_tax
                _add_ex(
                    exceptions,
                    code="RCM_BILL_PENDING_APPROVAL",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=rcm_tax,
                    narration=pending_narration,
                    ref=bill.bill_id,
                )
                items.append(
                    GSTR2BMatchItem(
                        status=GSTR2BMatchStatus.RCM_SELF_ASSESSED,
                        supplier_gstin=supplier_gstin,
                        supplier_name=bill.vendor_name,
                        invoice_no=bill.invoice_no or bill.bill_id,
                        invoice_date=bill.invoice_date,
                        books_taxable=bill.taxable_value,
                        books_tax=rcm_tax,
                        at_risk_itc=rcm_tax,
                        action_required=pending_action,
                        section=rcm_section,
                        gstr3b_table=rcm_table,
                    )
                )
            continue

        # Pair against GSTR-2B invoice if supplier GSTIN exists
        matched_idx = _pop_matching_2b(bill)
        g2b_inv = gstr2b_doc.invoices[matched_idx] if matched_idx is not None else None
        g2b_tax = _inv_tax(g2b_inv) if g2b_inv else ZERO
        g2b_taxable = g2b_inv.taxable_value if g2b_inv else ZERO
        g2b_name = (g2b_inv.supplier_name if g2b_inv and g2b_inv.supplier_name else bill.vendor_name)
        item_section = g2b_inv.section if g2b_inv is not None else "b2b"

        # 3. Sec 17(5) blocked credit or other-state CGST+SGST: NEVER claimable even if 2B shows itcavl="Y".
        # CBIC Circular 170/02/2022: gross ITC is shown in 4(A)(5) and reversed permanently in 4(B)(1).
        if bill.sec_17_5_blocked or bill.blocked_itc > ZERO:
            ineligible_cnt += 1
            ineligible_amt = max(bill.blocked_itc, g2b_tax)
            if g2b_inv is not None and g2b_tax >= bill.blocked_itc:
                inel_vec = _heads_from_inv(g2b_inv)
                inel_target: Decimal | None = None
            else:
                inel_vec = _heads_from_bill(bill)
                inel_target = ineligible_amt
            _add_heads(heads_4d1, inel_vec, target_total=inel_target)
            _add_heads(heads_4b1, inel_vec, target_total=inel_target)
            if g2b_inv is not None and g2b_inv.itc_available:
                _add_ex(
                    exceptions,
                    code="SEC_17_5_PORTAL_Y_BLOCKED",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ineligible_amt,
                    narration=(
                        f"The GST portal shows Rs {ineligible_amt} credit for invoice "
                        f"{bill.invoice_no} from {g2b_name}, but the law does not allow it "
                        "(Section 17(5) or the state rule). Lemon takes it out in Table 4(B)(1)."
                    ),
                    ref=bill.invoice_no or bill.bill_id,
                )
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.INELIGIBLE_SEC_17_5,
                    supplier_gstin=bill.vendor_gstin,
                    supplier_name=g2b_name,
                    invoice_no=bill.invoice_no or bill.bill_id,
                    invoice_date=bill.invoice_date or (g2b_inv.invoice_date if g2b_inv else None),
                    books_taxable=bill.taxable_value,
                    books_tax=books_tax,
                    gstr2b_taxable=g2b_taxable,
                    gstr2b_tax=g2b_tax,
                    safe_claimable_itc=ZERO,
                    ineligible_itc=ineligible_amt,
                    action_required=(
                        f"Show full Rs {ineligible_amt} ITC in GSTR-3B Table 4(A)(5) and reverse "
                        "it in Table 4(B)(1) — do NOT net-claim."
                    ),
                    section=item_section,
                    gstr3b_table="4(B)(1)",
                )
            )
            continue

        # Skip domestic unregistered Rs 0 GST bills (not expected in B2B GSTR-2B)
        if not bill.vendor_gstin_valid or books_tax == ZERO:
            continue

        # 4. Unapproved domestic book bill still sitting in Founder Queue
        if not bill.posted_to_ledger:
            at_risk_total += books_tax
            mismatch_cnt += 1
            _add_ex(
                exceptions,
                code="UNAPPROVED_BOOK_BILL_HELD",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=books_tax,
                narration=(
                    f"Bill {bill.invoice_no or bill.bill_id} from {bill.vendor_name} still needs "
                    f"your OK. Until then its Rs {books_tax} GST credit is not claimed."
                ),
                ref=bill.bill_id,
            )
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.VALUE_MISMATCH,
                    supplier_gstin=bill.vendor_gstin,
                    supplier_name=g2b_name,
                    invoice_no=bill.invoice_no or bill.bill_id,
                    invoice_date=bill.invoice_date,
                    books_taxable=bill.taxable_value,
                    books_tax=books_tax,
                    gstr2b_taxable=g2b_taxable,
                    gstr2b_tax=g2b_tax,
                    tax_variance=books_tax - g2b_tax,
                    safe_claimable_itc=ZERO,
                    at_risk_itc=books_tax,
                    action_required="Verify & Approve this bill in Purchase Bill Vault first.",
                    section=item_section,
                    gstr3b_table="4(A)(5)",
                )
            )
            continue

        # 5. Registered & posted domestic eligible bill vs GSTR-2B
        if g2b_inv is None:
            missing_cnt += 1
            at_risk_total += books_tax
            _add_ex(
                exceptions,
                code="ITC_MISSING_IN_GSTR2B",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=books_tax,
                narration=(
                    f"{bill.vendor_name} has not reported invoice {bill.invoice_no} to the GST "
                    f"portal yet. You can claim its Rs {books_tax} GST credit once it is in your "
                    "GSTR-2B (Rule 36(4))."
                ),
                ref=bill.invoice_no,
            )
            nudges.append(
                _build_whatsapp_nudge(
                    vendor_name=bill.vendor_name,
                    vendor_gstin=bill.vendor_gstin,
                    invoice_no=bill.invoice_no,
                    invoice_date=bill.invoice_date,
                    issue_status=GSTR2BMatchStatus.MISSING_IN_2B,
                    stuck_itc=books_tax,
                    brand_gstin=norm_brand_gstin or doc_gstin,
                    books_tax=books_tax,
                    g2b_tax=ZERO,
                )
            )
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.MISSING_IN_2B,
                    supplier_gstin=bill.vendor_gstin,
                    supplier_name=bill.vendor_name,
                    invoice_no=bill.invoice_no,
                    invoice_date=bill.invoice_date,
                    books_taxable=bill.taxable_value,
                    books_tax=books_tax,
                    gstr2b_taxable=ZERO,
                    gstr2b_tax=ZERO,
                    tax_variance=books_tax,
                    safe_claimable_itc=ZERO,
                    at_risk_itc=books_tax,
                    action_required=f"Send WhatsApp nudge to {bill.vendor_name} to file GSTR-1.",
                    section="b2b",
                    gstr3b_table="4(A)(5)",
                )
            )
            continue

        if not g2b_inv.itc_available:
            ineligible_cnt += 1
            _add_heads(heads_4d1, _heads_from_bill(bill), target_total=books_tax)
            _add_ex(
                exceptions,
                code="GSTR2B_PORTAL_INELIGIBLE",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=books_tax,
                narration=(
                    f"The GST portal does not allow the Rs {books_tax} credit of invoice "
                    f"{bill.invoice_no} from {g2b_name}"
                    + (f": {g2b_inv.portal_reason}" if g2b_inv.portal_reason else ".")
                ),
                ref=bill.invoice_no,
            )
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.INELIGIBLE_SEC_17_5,
                    supplier_gstin=bill.vendor_gstin,
                    supplier_name=g2b_name,
                    invoice_no=bill.invoice_no,
                    invoice_date=bill.invoice_date,
                    books_taxable=bill.taxable_value,
                    books_tax=books_tax,
                    gstr2b_taxable=g2b_taxable,
                    gstr2b_tax=g2b_tax,
                    safe_claimable_itc=ZERO,
                    ineligible_itc=books_tax,
                    action_required="Marked Ineligible on GST portal — do NOT claim in GSTR-3B.",
                    section=item_section,
                    gstr3b_table="4(D)(1)",
                )
            )
            continue

        if g2b_inv.reverse_charge:
            mismatch_cnt += 1
            at_risk_total += books_tax
            _add_ex(
                exceptions,
                code="GSTR2B_DOMESTIC_RCM_DETECTED",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=g2b_tax,
                narration=(
                    f"The GST portal marks invoice {bill.invoice_no} from {g2b_name} as reverse "
                    f"charge. You must pay its Rs {g2b_tax} GST yourself (Table 3.1(d)) before "
                    "you claim it (Table 4(A)(3)). Check the bill."
                ),
                ref=bill.invoice_no,
            )
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.RCM_SELF_ASSESSED,
                    supplier_gstin=bill.vendor_gstin,
                    supplier_name=g2b_name,
                    invoice_no=bill.invoice_no,
                    invoice_date=bill.invoice_date,
                    books_taxable=bill.taxable_value,
                    books_tax=books_tax,
                    gstr2b_taxable=g2b_taxable,
                    gstr2b_tax=g2b_tax,
                    safe_claimable_itc=ZERO,
                    at_risk_itc=books_tax,
                    action_required="Mark bill as Reverse Charge (RCM) so Table 3.1(d) tax is paid first.",
                    section=item_section,
                    gstr3b_table="4(A)(3)",
                )
            )
            continue

        # Tax-head compatibility check (Books IGST vs GSTR-2B CGST+SGST cannot silently auto-match)
        heads_match = ((bill.igst > ZERO) == (g2b_inv.igst > ZERO)) and (
            ((bill.cgst + bill.sgst) > ZERO) == ((g2b_inv.cgst + g2b_inv.sgst) > ZERO)
        )
        tax_diff = abs(books_tax - g2b_tax)
        taxable_diff = abs(bill.taxable_value - g2b_taxable)

        if not heads_match:
            mismatch_cnt += 1
            at_risk_total += books_tax
            _add_ex(
                exceptions,
                code="GSTR2B_TAX_HEAD_MISMATCH",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=books_tax,
                narration=(
                    f"Invoice {bill.invoice_no} from {g2b_name} has another kind of GST on the "
                    "GST portal than on your bill (IGST instead of CGST and SGST, or the other "
                    "way round). Ask the supplier to correct the place of supply."
                ),
                ref=bill.invoice_no,
            )
            nudges.append(
                _build_whatsapp_nudge(
                    vendor_name=g2b_name,
                    vendor_gstin=bill.vendor_gstin,
                    invoice_no=bill.invoice_no,
                    invoice_date=bill.invoice_date,
                    issue_status=GSTR2BMatchStatus.VALUE_MISMATCH,
                    stuck_itc=books_tax,
                    brand_gstin=norm_brand_gstin or doc_gstin,
                    books_tax=books_tax,
                    g2b_tax=g2b_tax,
                    detail_note="Place of Supply / tax head (IGST vs CGST+SGST) mismatches between the invoice and GSTR-2B",
                )
            )
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.VALUE_MISMATCH,
                    supplier_gstin=bill.vendor_gstin,
                    supplier_name=g2b_name,
                    invoice_no=bill.invoice_no,
                    invoice_date=bill.invoice_date,
                    books_taxable=bill.taxable_value,
                    books_tax=books_tax,
                    gstr2b_taxable=g2b_taxable,
                    gstr2b_tax=g2b_tax,
                    tax_variance=books_tax,
                    safe_claimable_itc=ZERO,
                    at_risk_itc=books_tax,
                    action_required="Ask supplier to correct IGST vs CGST+SGST Place of Supply.",
                    section=item_section,
                    gstr3b_table="4(A)(5)",
                )
            )
            continue

        if tax_diff <= TOLERANCE_INR and taxable_diff <= TOLERANCE_INR:
            matched_cnt += 1
            safe_amt = min(books_tax, g2b_tax)
            if books_tax <= g2b_tax:
                _add_heads(heads_4a5, _heads_from_bill(bill), target_total=safe_amt)
            else:
                _add_heads(heads_4a5, _heads_from_inv(g2b_inv), target_total=safe_amt)
            item_notes: tuple[str, ...] = ()
            action_required = (
                "Clean match — safe to claim 100% in GSTR-3B Table 4(A)(5)."
            )
            if is_prior_period_bill and _is_valid_mmyyyy(doc_period):
                late_vendor = bill.vendor_name.strip() or g2b_name or "Supplier"
                late_invoice = bill.invoice_no.strip() or bill.bill_id
                late_base = (
                    f"{late_vendor} reported your {_month_year_label(bill_period)} bill "
                    f"{late_invoice} only now. Rs {format(safe_amt, ',.2f')} GST credit is in "
                    "this return."
                )
                if choice_for_period == "claim":
                    item_notes = (late_base + " You confirmed it was not claimed before.",)
                else:
                    late_note = late_base + " Confirm that you have not claimed it before."
                    item_notes = (late_note,)
                    action_required = late_note
                    _add_ex(
                        exceptions,
                        code="LATE_SUPPLIER_CREDIT_CONFIRM",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=safe_amt,
                        narration=late_note,
                        ref=bill.bill_id,
                        metadata={
                            "bill_id": bill.bill_id,
                            "vendor_name": late_vendor,
                            "invoice_no": late_invoice,
                            "invoice_date": (
                                bill.invoice_date.isoformat()
                                if bill.invoice_date is not None
                                else ""
                            ),
                            "return_period": doc_period,
                        },
                    )
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.MATCHED,
                    supplier_gstin=bill.vendor_gstin,
                    supplier_name=g2b_name,
                    invoice_no=bill.invoice_no,
                    invoice_date=bill.invoice_date,
                    books_taxable=bill.taxable_value,
                    books_tax=books_tax,
                    gstr2b_taxable=g2b_taxable,
                    gstr2b_tax=g2b_tax,
                    tax_variance=books_tax - g2b_tax,
                    safe_claimable_itc=safe_amt,
                    action_required=action_required,
                    notes=item_notes,
                    section=item_section,
                    gstr3b_table="4(A)(5)",
                )
            )
        else:
            mismatch_cnt += 1
            # CGST Rule 36(4): cap claim at the LOWER of Books and GSTR-2B per tax head
            safe_amt = min(books_tax, g2b_tax)
            if books_tax <= g2b_tax:
                _add_heads(heads_4a5, _heads_from_bill(bill), target_total=safe_amt)
            else:
                _add_heads(heads_4a5, _heads_from_inv(g2b_inv), target_total=safe_amt)
            shortfall = max(ZERO, books_tax - g2b_tax)
            at_risk_amt = shortfall if shortfall > ZERO else (g2b_tax - books_tax)
            at_risk_total += shortfall
            _add_ex(
                exceptions,
                code="GSTR2B_VALUE_MISMATCH",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=tax_diff,
                narration=(
                    f"Invoice {bill.invoice_no} from {g2b_name} has Rs {books_tax} GST in your "
                    f"books, but Rs {g2b_tax} on the GST portal. Lemon claims Rs {safe_amt}."
                ),
                ref=bill.invoice_no,
            )
            if shortfall > ZERO:
                nudges.append(
                    _build_whatsapp_nudge(
                        vendor_name=g2b_name,
                        vendor_gstin=bill.vendor_gstin,
                        invoice_no=bill.invoice_no,
                        invoice_date=bill.invoice_date,
                        issue_status=GSTR2BMatchStatus.VALUE_MISMATCH,
                        stuck_itc=shortfall,
                        brand_gstin=norm_brand_gstin or doc_gstin,
                        books_tax=books_tax,
                        g2b_tax=g2b_tax,
                    )
                )
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.VALUE_MISMATCH,
                    supplier_gstin=bill.vendor_gstin,
                    supplier_name=g2b_name,
                    invoice_no=bill.invoice_no,
                    invoice_date=bill.invoice_date,
                    books_taxable=bill.taxable_value,
                    books_tax=books_tax,
                    gstr2b_taxable=g2b_taxable,
                    gstr2b_tax=g2b_tax,
                    tax_variance=books_tax - g2b_tax,
                    safe_claimable_itc=safe_amt,
                    at_risk_itc=at_risk_amt,
                    action_required=(
                        f"Safe to claim Rs {safe_amt} now; nudge {g2b_name} for missing Rs {shortfall}."
                        if shortfall > ZERO
                        else f"GSTR-2B is Rs {g2b_tax - books_tax} higher than Books — verify before accepting in IMS."
                    ),
                    section=item_section,
                    gstr3b_table="4(A)(5)",
                )
            )

    # 6. Process remaining unmatched GSTR-2B invoices (ONLY_IN_2B or portal-ineligible)
    for idx, inv in enumerate(gstr2b_doc.invoices):
        if idx in consumed_2b or idx in duplicate_2b_indices:
            continue
        g2b_tax = _inv_tax(inv)
        ctin = inv.supplier_gstin.strip().upper()
        name = inv.supplier_name or ctin
        if not inv.itc_available:
            ineligible_cnt += 1
            _add_heads(heads_4d1, _heads_from_inv(inv))
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.INELIGIBLE_SEC_17_5,
                    supplier_gstin=ctin,
                    supplier_name=name,
                    invoice_no=inv.invoice_no,
                    invoice_date=inv.invoice_date,
                    gstr2b_taxable=inv.taxable_value,
                    gstr2b_tax=g2b_tax,
                    ineligible_itc=g2b_tax,
                    action_required="Marked Ineligible on GSTR-2B — leave out of ITC claim.",
                    section=inv.section,
                    gstr3b_table="4(D)(1)",
                )
            )
            continue

        if inv.reverse_charge:
            only_2b_cnt += 1
            _add_ex(
                exceptions,
                code="GSTR2B_DOMESTIC_RCM_DETECTED",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=g2b_tax,
                narration=(
                    f"The GST portal lists invoice {inv.invoice_no} from {name} as reverse charge, "
                    f"but it is not in your books. Add the bill: you must pay its Rs {g2b_tax} GST "
                    "yourself."
                ),
                ref=inv.invoice_no,
            )
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.RCM_SELF_ASSESSED,
                    supplier_gstin=ctin,
                    supplier_name=name,
                    invoice_no=inv.invoice_no,
                    invoice_date=inv.invoice_date,
                    gstr2b_taxable=inv.taxable_value,
                    gstr2b_tax=g2b_tax,
                    safe_claimable_itc=ZERO,
                    action_required="Book this Reverse Charge bill in Purchase Vault first.",
                    section=inv.section,
                    gstr3b_table="4(A)(3)",
                )
            )
            continue

        only_2b_cnt += 1
        only_2b_total += g2b_tax
        _add_ex(
            exceptions,
            code="INVOICE_ONLY_IN_GSTR2B",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=g2b_tax,
            narration=(
                f"The GST portal lists invoice {inv.invoice_no} from {name}, but it is not in your "
                f"books. Add the bill to claim its Rs {g2b_tax} GST credit."
            ),
            ref=inv.invoice_no,
        )
        items.append(
            GSTR2BMatchItem(
                status=GSTR2BMatchStatus.ONLY_IN_2B,
                supplier_gstin=ctin,
                supplier_name=name,
                invoice_no=inv.invoice_no,
                invoice_date=inv.invoice_date,
                gstr2b_taxable=inv.taxable_value,
                gstr2b_tax=g2b_tax,
                tax_variance=-g2b_tax,
                safe_claimable_itc=ZERO,
                action_required=(
                    f"Extra Rs {g2b_tax} ITC found! Upload/verify this bill in Purchase Vault to claim it."
                ),
                section=inv.section,
                gstr3b_table="4(A)(5)",
            )
        )

    # 6b. Route Import of Goods BOEs (impg / impgsez) -> Table 4(A)(1) or 4(D)(1)
    seen_boe_keys: set[tuple[str, str, str]] = set()
    for boe in gstr2b_doc.imports:
        ctin = boe.supplier_gstin.strip().upper()
        boe_tax = _inv_tax(boe)
        boe_key = (boe.section, boe.port_code, _norm_exact_inv(boe.invoice_no))
        if boe_key in seen_boe_keys:
            _add_ex(
                exceptions,
                code="DUPLICATE_GSTR2B_BOE",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=boe_tax,
                narration=(
                    f"Duplicate import Bill of Entry '{boe.invoice_no}' (port {boe.port_code or 'NA'}) "
                    f"inside GSTR-2B section '{boe.section}'. Verify with your CA so import ITC "
                    "is not double-counted."
                ),
                ref=boe.invoice_no or boe.section,
            )
            continue
        seen_boe_keys.add(boe_key)
        name = boe.supplier_name or (
            f"Customs ICEGATE ({boe.port_code})" if boe.port_code else "Customs ICEGATE"
        )
        if not boe.itc_available:
            _add_heads(heads_4d1, _heads_from_inv(boe))
            ineligible_cnt += 1
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.INELIGIBLE_SEC_17_5,
                    supplier_gstin=ctin,
                    supplier_name=name,
                    invoice_no=boe.invoice_no,
                    invoice_date=boe.invoice_date,
                    gstr2b_taxable=boe.taxable_value,
                    gstr2b_tax=boe_tax,
                    ineligible_itc=boe_tax,
                    action_required=(
                        "Import BOE is marked Ineligible ('N') on GSTR-2B — route Rs "
                        f"{boe_tax} to Table 4(D)(1) and do not claim."
                    ),
                    section=boe.section,
                    gstr3b_table="4(D)(1)",
                )
            )
            continue
        _add_heads(heads_4a1, _heads_from_inv(boe))
        import_goods_count += 1
        items.append(
            GSTR2BMatchItem(
                status=GSTR2BMatchStatus.IMPORT_OF_GOODS,
                supplier_gstin=ctin,
                supplier_name=name,
                invoice_no=boe.invoice_no,
                invoice_date=boe.invoice_date,
                gstr2b_taxable=boe.taxable_value,
                gstr2b_tax=boe_tax,
                safe_claimable_itc=boe_tax,
                action_required=(
                    f"Claim import of goods ITC Rs {boe_tax} in GSTR-3B Table 4(A)(1) "
                    f"(BOE {boe.invoice_no}, port {boe.port_code or 'NA'})."
                ),
                section=boe.section,
                gstr3b_table="4(A)(1)",
            )
        )
        if boe.is_amendment:
            _add_ex(
                exceptions,
                code="GSTR2B_BOE_AMENDED",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=boe_tax,
                narration=(
                    f"Amended import BOE '{boe.invoice_no}' ({boe.section}) found in GSTR-2B "
                    f"with Rs {boe_tax} IGST/cess. Your CA must verify differential customs ITC "
                    "against the prior period before claiming."
                ),
                ref=boe.invoice_no or boe.section,
            )

    # 6c. Route ISD credit rows (isd / isda) -> Table 4(A)(4), 4(B) or 4(D)(1)
    seen_isd_keys: set[tuple[str, str, str, str]] = set()
    for doc in gstr2b_doc.isd_credits:
        ctin = doc.supplier_gstin.strip().upper()
        doc_tax = _inv_tax(doc)
        name = doc.supplier_name or ctin
        isd_key = (
            doc.section,
            ctin,
            doc.doc_type,
            _norm_exact_inv(doc.invoice_no),
        )
        if isd_key in seen_isd_keys:
            _add_ex(
                exceptions,
                code="DUPLICATE_GSTR2B_ISD",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=doc_tax,
                narration=(
                    f"Duplicate ISD document '{doc.invoice_no}' ({doc.doc_type}) from {name} "
                    f"inside GSTR-2B section '{doc.section}'. Verify with your CA so ISD ITC "
                    "is not double-counted."
                ),
                ref=doc.invoice_no or doc.section,
            )
            continue
        seen_isd_keys.add(isd_key)
        if not doc.itc_available:
            ineligible_cnt += 1
            if doc.doc_type != "ISDC":
                _add_heads(heads_4d1, _heads_from_inv(doc))
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.INELIGIBLE_SEC_17_5,
                    supplier_gstin=ctin,
                    supplier_name=name,
                    invoice_no=doc.invoice_no,
                    invoice_date=doc.invoice_date,
                    gstr2b_taxable=doc.taxable_value,
                    gstr2b_tax=doc_tax,
                    ineligible_itc=doc_tax,
                    action_required=(
                        "ISD document is marked Ineligible on GSTR-2B — route it to "
                        "Table 4(D)(1) and do not claim."
                    ),
                    section=doc.section,
                    gstr3b_table="4(D)(1)",
                )
            )
            continue
        if doc.doc_type == "ISDI":
            _add_heads(heads_4a4, _heads_from_inv(doc))
            isd_credit_count += 1
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.ISD_CREDIT,
                    supplier_gstin=ctin,
                    supplier_name=name,
                    invoice_no=doc.invoice_no,
                    invoice_date=doc.invoice_date,
                    gstr2b_taxable=doc.taxable_value,
                    gstr2b_tax=doc_tax,
                    safe_claimable_itc=doc_tax,
                    action_required=(
                        f"Claim Rs {doc_tax} ISD credit in GSTR-3B Table 4(A)(4) "
                        f"(ISD document {doc.invoice_no})."
                    ),
                    section=doc.section,
                    gstr3b_table="4(A)(4)",
                )
            )
            continue
        # ISDC (ISD Credit Note): reduce Table 4(A)(4) per tax head and flag Table 4(B) review
        _add_heads(heads_4a4, _heads_from_inv(doc), sign=Decimal("-1"))
        isd_credit_count += 1
        _add_ex(
            exceptions,
            code="GSTR2B_ISD_CREDIT_NOTE",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=doc_tax,
            narration=(
                f"ISD Credit Note '{doc.invoice_no}' from {name} reduces available ISD credit "
                f"by Rs {doc_tax} (Table 4(B)). Verify GSTR-6 credit note distribution."
            ),
            ref=doc.invoice_no or doc.section,
        )
        items.append(
            GSTR2BMatchItem(
                status=GSTR2BMatchStatus.ISD_CREDIT,
                supplier_gstin=ctin,
                supplier_name=name,
                invoice_no=doc.invoice_no,
                invoice_date=doc.invoice_date,
                gstr2b_taxable=doc.taxable_value,
                gstr2b_tax=doc_tax,
                tax_variance=-doc_tax,
                safe_claimable_itc=-doc_tax,
                action_required=(
                    f"Reduce ISD ITC by Rs {doc_tax} via GSTR-3B Table 4(B) for ISD Credit Note "
                    f"{doc.invoice_no}."
                ),
                section=doc.section,
                gstr3b_table="4(B)",
            )
        )

    # 7. Process CDNR Credit/Debit Notes in GSTR-2B safely (Sec 16(2) & Rule 36(4))
    cdnr_adj = ZERO
    notes_seen: set[str] = set()

    def _booked_note(
        ctin: str, note_no: str, day: date | None
    ) -> PurchaseBillResult | None:
        for same in (_norm_exact_inv, _norm_relaxed_inv):
            for booked in booked_notes:
                if (
                    booked.bill_id not in notes_seen
                    and booked.vendor_gstin.strip().upper() == ctin
                    and same(booked.invoice_no) == same(note_no)
                    and may_be_same_bill(booked.invoice_date, day)
                ):
                    notes_seen.add(booked.bill_id)
                    return booked
        return None

    for note in gstr2b_doc.credit_debit_notes:
        n_tax = _inv_tax(note)
        ctin = note.supplier_gstin.strip().upper()
        name = note.supplier_name or ctin
        in_books = (
            _booked_note(ctin, note.invoice_no, note.invoice_date)
            if note.doc_type == "CN"
            else None
        )
        if note.doc_type == "CN":
            if not note.itc_available:
                # Portal marked this Credit Note Ineligible (e.g. Sec 17(5) blocked) — do NOT double-reduce valid ITC!
                ineligible_cnt += 1
                items.append(
                    GSTR2BMatchItem(
                        status=GSTR2BMatchStatus.INELIGIBLE_SEC_17_5,
                        supplier_gstin=ctin,
                        supplier_name=name,
                        invoice_no=f"CN {note.invoice_no}".strip(),
                        invoice_date=note.invoice_date,
                        gstr2b_taxable=note.taxable_value,
                        gstr2b_tax=n_tax,
                        ineligible_itc=n_tax,
                        action_required="Supplier Credit Note marked Ineligible ('N') on portal — valid ITC untouched.",
                        section=note.section,
                        gstr3b_table="4(D)(1)",
                    )
                )
                continue
            if note.reverse_charge:
                _add_heads(heads_4a3, _heads_from_inv(note), sign=Decimal("-1"))
                cn_narration = (
                    f"Credit note {note.invoice_no} from {name} lowers your reverse charge "
                    f"credit by Rs {n_tax} (Table 4(A)(3))."
                )
            else:
                cdnr_adj = _q(cdnr_adj - n_tax)
                _add_heads(heads_4a5, _heads_from_inv(note), sign=Decimal("-1"))
                cn_narration = (
                    f"Credit note {note.invoice_no} from {name} lowers your GST credit by "
                    f"Rs {n_tax}."
                )
            if in_books is not None:
                note_tax = _q(-(in_books.cgst + in_books.sgst + in_books.igst))
                gap = _q(note_tax - n_tax)
                same_amount = abs(gap) <= Decimal("1.00")
                if not same_amount:
                    _add_ex(
                        exceptions,
                        code="GSTR2B_SUPPLIER_CREDIT_NOTE",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=abs(gap),
                        narration=(
                            f"Credit note {note.invoice_no} from {name} has Rs {note_tax} GST in "
                            f"your books and Rs {n_tax} on the GST portal. Lemon uses the "
                            "portal's figure. Ask the supplier which one is right."
                        ),
                        ref=in_books.bill_id,
                        metadata={"gstr3b_table": "4(B)"},
                    )
                items.append(
                    GSTR2BMatchItem(
                        status=(
                            GSTR2BMatchStatus.MATCHED
                            if same_amount
                            else GSTR2BMatchStatus.VALUE_MISMATCH
                        ),
                        supplier_gstin=ctin,
                        supplier_name=name,
                        invoice_no=f"CN {note.invoice_no}".strip(),
                        invoice_date=note.invoice_date,
                        books_taxable=_q(-in_books.taxable_value),
                        books_tax=note_tax,
                        gstr2b_taxable=note.taxable_value,
                        gstr2b_tax=n_tax,
                        tax_variance=gap,
                        safe_claimable_itc=-n_tax,
                        action_required=(
                            "In your books and on the GST portal. It lowers this month's GST "
                            f"credit by Rs {n_tax}, once."
                        ),
                        section=note.section,
                        gstr3b_table="4(B)",
                    )
                )
                continue
            _add_ex(
                exceptions,
                code="GSTR2B_SUPPLIER_CREDIT_NOTE",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=n_tax,
                narration=cn_narration,
                ref=note.invoice_no,
                metadata={"gstr3b_table": "4(B)"},
            )
            items.append(
                GSTR2BMatchItem(
                    status=GSTR2BMatchStatus.VALUE_MISMATCH,
                    supplier_gstin=ctin,
                    supplier_name=name,
                    invoice_no=f"CN {note.invoice_no}".strip(),
                    invoice_date=note.invoice_date,
                    gstr2b_taxable=note.taxable_value,
                    gstr2b_tax=n_tax,
                    tax_variance=-n_tax,
                    safe_claimable_itc=-n_tax,
                    action_required=f"Credit Note reduces eligible GSTR-3B ITC by Rs {n_tax} (Table 4(B)).",
                    section=note.section,
                    gstr3b_table="4(B)",
                )
            )
        else:
            # Debit Note (DN): NEVER auto-claim unbooked DN directly without verifying in Books!
            if not note.itc_available:
                ineligible_cnt += 1
                _add_heads(heads_4d1, _heads_from_inv(note))
                items.append(
                    GSTR2BMatchItem(
                        status=GSTR2BMatchStatus.INELIGIBLE_SEC_17_5,
                        supplier_gstin=ctin,
                        supplier_name=name,
                        invoice_no=f"DN {note.invoice_no}".strip(),
                        invoice_date=note.invoice_date,
                        gstr2b_taxable=note.taxable_value,
                        gstr2b_tax=n_tax,
                        ineligible_itc=n_tax,
                        action_required="Supplier Debit Note marked Ineligible on GSTR-2B — do NOT claim.",
                        section=note.section,
                        gstr3b_table="4(D)(1)",
                    )
                )
            else:
                only_2b_cnt += 1
                only_2b_total += n_tax
                dn_table = "4(A)(3)" if note.reverse_charge else "4(A)(5)"
                _add_ex(
                    exceptions,
                    code="INVOICE_ONLY_IN_GSTR2B",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=n_tax,
                    narration=(
                        f"The GST portal lists debit note {note.invoice_no} from {name}, but it is "
                        f"not in your books. Add it to claim its Rs {n_tax} GST credit."
                    ),
                    ref=note.invoice_no,
                )
                items.append(
                    GSTR2BMatchItem(
                        status=GSTR2BMatchStatus.ONLY_IN_2B,
                        supplier_gstin=ctin,
                        supplier_name=name,
                        invoice_no=f"DN {note.invoice_no}".strip(),
                        invoice_date=note.invoice_date,
                        gstr2b_taxable=note.taxable_value,
                        gstr2b_tax=n_tax,
                        tax_variance=-n_tax,
                        safe_claimable_itc=ZERO,
                        action_required=f"Extra Rs {n_tax} Debit Note in GSTR-2B — upload/verify in Vault first.",
                        section=note.section,
                        gstr3b_table=dn_table,
                    )
                )

    # A credit note the supplier has not reported yet. Once the file is here, it alone decides the
    # claim, so nothing is taken off twice. When to give this credit back is a question for a CA.
    for booked in booked_notes:
        note_period = (
            _bill_return_period(booked.invoice_date) if booked.invoice_date is not None else ""
        )
        note_tax = _q(-(booked.cgst + booked.sgst + booked.igst))
        if (
            booked.bill_id in notes_seen
            or note_tax <= ZERO
            or _is_valid_mmyyyy(doc_period) and note_period not in {"", doc_period}
        ):
            continue
        name = booked.vendor_name or booked.vendor_gstin or "your supplier"
        _add_ex(
            exceptions,
            code="CREDIT_NOTE_NOT_IN_GSTR2B",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=note_tax,
            narration=(
                f"Credit note {booked.invoice_no or booked.bill_id} from {name} is in your books, "
                f"but {name} has not reported it on the GST portal yet. This month's claim still "
                f"has its Rs {note_tax} GST. Ask your CA whether to give it back this month."
            ),
            ref=booked.bill_id,
            metadata={"gstr3b_table": "4(B)"},
        )
        items.append(
            GSTR2BMatchItem(
                status=GSTR2BMatchStatus.MISSING_IN_2B,
                supplier_gstin=booked.vendor_gstin,
                supplier_name=name,
                invoice_no=f"CN {booked.invoice_no or booked.bill_id}",
                invoice_date=booked.invoice_date,
                books_taxable=_q(-booked.taxable_value),
                books_tax=note_tax,
                tax_variance=note_tax,
                action_required="Ask your CA whether to give this credit back this month.",
                section="cdnr",
                gstr3b_table="4(B)",
            )
        )

    # 8. The date the supplier filed is a second opinion on the date in the books
    date_questions = _date_questions(
        verified_bills,
        draft_by_bill_id,
        invoices=gstr2b_doc.invoices,
        credit_notes=[n for n in gstr2b_doc.credit_debit_notes if n.doc_type == "CN"],
        is_same_amount=_same_amounts,
        is_filed_for_another=_is_filed_for_another,
    )
    for question in date_questions:
        if question.is_other_month:  # it decides the month of the GST, so it waits for an answer
            _add_ex(
                exceptions,
                code="GST_RECORD_DATE_DIFFERS",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=question.gst,
                narration=(
                    f"Bill {question.invoice_no} from {question.vendor_name} has the date "
                    f"{_plain_day(question.books_date)} in your books, but the supplier filed it "
                    f"as {_plain_day(question.filed_date)}. Check the date on the bill."
                ),
                ref=question.bill_id,
            )

    overflow_4a5 = _clamp_heads_to_4b(heads_4a5)
    net_reversal_emitted = False
    if overflow_4a5 > ZERO:
        net_reversal_emitted = True
        _add_ex(
            exceptions,
            code="NET_ITC_REVERSAL_REQUIRED",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=overflow_4a5,
            narration=(
                f"Your suppliers' credit notes are Rs {overflow_4a5} more than this month's GST "
                "credit. Ask your CA to report the rest in Table 4(B)(2)."
            ),
            ref="CDNR",
        )
    isd_overflow = _clamp_heads_to_4b(heads_4a4)
    if isd_overflow > ZERO and not net_reversal_emitted:
        net_reversal_emitted = True
        _add_ex(
            exceptions,
            code="NET_ITC_REVERSAL_REQUIRED",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=isd_overflow,
            narration=(
                f"ISD Credit Notes exceed available ISD ITC by Rs {isd_overflow}; "
                "report net reversal in GSTR-3B Table 4(B)(2) under the same tax head."
            ),
            ref="ISD",
        )
    rcm_overflow = _q(_clamp_heads_to_4b(heads_4a3) + _clamp_heads_to_4b(heads_4a2))
    if rcm_overflow > ZERO and not net_reversal_emitted:
        net_reversal_emitted = True
        _add_ex(
            exceptions,
            code="NET_ITC_REVERSAL_REQUIRED",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=rcm_overflow,
            narration=(
                f"RCM Credit Notes exceed available RCM ITC by Rs {rcm_overflow}; "
                "report net reversal in GSTR-3B Table 4(B)(2) under the same tax head."
            ),
            ref="RCM",
        )

    net_4a5 = _sum_heads(heads_4a5)
    isd_4a4 = _sum_heads(heads_4a4)
    rcm_4a3 = _sum_heads(heads_4a3)
    rcm_4a2 = _sum_heads(heads_4a2)
    import_4a1 = _sum_heads(heads_4a1)
    ineligible_4d1 = _sum_heads(heads_4d1)
    reversal_4b1 = _sum_heads(heads_4b1)
    net_reversal_4b = _sum_heads(heads_4b)

    has_block = any(e.severity == SafeEndState.HARD_INTEGRITY_BLOCK for e in exceptions)
    has_review = any(e.severity == SafeEndState.NEEDS_REVIEW for e in exceptions)
    if has_block:
        safe_end_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif has_review:
        safe_end_state = SafeEndState.NEEDS_REVIEW
    else:
        safe_end_state = SafeEndState.AUTO_VERIFIED

    if safe_end_state == SafeEndState.AUTO_VERIFIED:
        summary_parts = [
            f"All matched cleanly. Rs {_q(net_4a5)} can be claimed in GSTR-3B Table 4(A)(5)."
        ]
        if rcm_4a3 > ZERO:
            summary_parts.append(
                f"Rs {_q(rcm_4a3)} Indian reverse-charge credit is in Table 4(A)(3)."
            )
        if rcm_4a2 > ZERO:
            summary_parts.append(
                f"Rs {_q(rcm_4a2)} imported services credit is in Table 4(A)(2)."
            )
        if import_4a1 > ZERO:
            summary_parts.append(
                f"Rs {_q(import_4a1)} import of goods credit is in Table 4(A)(1)."
            )
        if isd_4a4 > ZERO:
            summary_parts.append(f"Rs {_q(isd_4a4)} ISD credit is in Table 4(A)(4).")
        summary = " ".join(summary_parts)
    else:
        summary_parts = [
            f"Safe to claim now: Rs {_q(net_4a5)} in GSTR-3B Table 4(A)(5)."
        ]
        if rcm_4a3 > ZERO:
            summary_parts.append(
                f"Rs {_q(rcm_4a3)} Indian reverse-charge credit is in Table 4(A)(3)."
            )
        if rcm_4a2 > ZERO:
            summary_parts.append(
                f"Rs {_q(rcm_4a2)} imported services credit is in Table 4(A)(2)."
            )
        if at_risk_total > ZERO:
            summary_parts.append(
                f"Rs {_q(at_risk_total)} GST credit is stuck or mismatched with suppliers."
            )
        if only_2b_total > ZERO:
            summary_parts.append(
                f"Rs {_q(only_2b_total)} extra unclaimed credit was found in GSTR-2B."
            )
        if ineligible_4d1 > ZERO:
            summary_parts.append(
                f"Rs {_q(ineligible_4d1)} is blocked under Sec 17(5): full credit in Table 4(A)(5), reversed in Table 4(B)(1)."
            )
        if import_4a1 > ZERO:
            summary_parts.append(
                f"Rs {_q(import_4a1)} import of goods credit is in Table 4(A)(1)."
            )
        if isd_4a4 > ZERO:
            summary_parts.append(f"Rs {_q(isd_4a4)} ISD credit is in Table 4(A)(4).")
        summary = " ".join(summary_parts)

    return GSTR2BReconResult(
        safe_end_state=safe_end_state,
        recipient_gstin=doc_gstin or norm_brand_gstin,
        return_period=gstr2b_doc.return_period,
        total_books_bills=max(
            0, len(verified_bills) - len(not_invoices) - out_of_period_skipped
        ),
        total_2b_invoices=len(gstr2b_doc.invoices),
        matched_count=matched_cnt,
        value_mismatch_count=mismatch_cnt,
        missing_in_2b_count=missing_cnt,
        ineligible_count=ineligible_cnt,
        only_in_2b_count=only_2b_cnt,
        rcm_self_assessed_count=rcm_cnt,
        safe_claimable_itc_table_4a5=_q(net_4a5),
        rcm_itc_table_4a3=_q(rcm_4a3),
        rcm_itc_table_4a2=_q(rcm_4a2),
        at_risk_itc_missing_or_mismatch=_q(at_risk_total),
        ineligible_itc_table_4d1=_q(ineligible_4d1),
        unbooked_only_in_2b_itc=_q(only_2b_total),
        cdnr_net_itc_adjustment=_q(cdnr_adj),
        net_itc_reversal_table_4b=_q(net_reversal_4b),
        table_4b1_sec_17_5_reversal=_q(reversal_4b1),
        items=tuple(items),
        whatsapp_nudges=tuple(nudges),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
        import_goods_itc_table_4a1=_q(import_4a1),
        isd_itc_table_4a4=_q(isd_4a4),
        import_goods_count=import_goods_count,
        isd_credit_count=isd_credit_count,
        itcsumm_present=gstr2b_doc.itcsumm.present,
        itcsumm_verified=gstr2b_doc.itcsumm.verified,
        section_counts=dict(gstr2b_doc.section_counts),
        credit_choice_notes=tuple(credit_choice_notes),
        date_questions=date_questions,
        gstr3b_table_totals={
            "4(A)(1)": _q(import_4a1),
            "4(A)(3)": _q(rcm_4a3),
            "4(A)(2)": _q(rcm_4a2),
            "4(A)(4)": _q(isd_4a4),
            "4(A)(5)": _q(net_4a5),
            "4(B)": _q(net_reversal_4b),
            "4(B)(1)": _q(reversal_4b1),
            "4(D)(1)": _q(ineligible_4d1),
        },
        gstr3b_table_heads={
            "4(A)(1)": _heads_model(heads_4a1),
            "4(A)(3)": _heads_model(heads_4a3),
            "4(A)(2)": _heads_model(heads_4a2),
            "4(A)(4)": _heads_model(heads_4a4),
            "4(A)(5)": _heads_model(heads_4a5),
            "4(B)": _heads_model(heads_4b),
            "4(B)(1)": _heads_model(heads_4b1),
            "4(D)(1)": _heads_model(heads_4d1),
        },
    )
