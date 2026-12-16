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

import re
from datetime import date
from decimal import Decimal
from urllib.parse import quote

from src.engine.gst import VALID_STATE_CODES, _is_safe_decimal, _q, validate_gstin
from src.engine.purchase_bills import reconcile_purchase_bill_batch
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    GSTR2BDocument,
    GSTR2BInvoice,
    GSTR2BMatchItem,
    GSTR2BMatchStatus,
    GSTR2BReconResult,
    MAX_SAFE_MONEY,
    PurchaseBillDraft,
    PurchaseBillResult,
    ReconciliationException,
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


def _inv_tax(inv: GSTR2BInvoice) -> Decimal:
    return _q(inv.cgst + inv.sgst + inv.igst)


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


def _add_ex(
    exceptions: list[ReconciliationException],
    *,
    code: str,
    severity: SafeEndState,
    bucket: TriageBucket,
    amount_diff: Decimal,
    narration: str,
    ref: str,
) -> None:
    exceptions.append(
        ReconciliationException(
            source="gstr2b",
            code=code,
            severity=severity,
            bucket=bucket,
            amount_diff=_q(amount_diff),
            narration=narration,
            metadata={"ref": ref},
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
            narration=f"Your brand GSTIN '{norm_brand_gstin}' failed the 15-digit Mod-36 check.",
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
                narration=f"GSTR-2B recipient GSTIN '{doc_gstin}' failed Mod-36 checksum validation.",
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
                    f"Wrong GSTR-2B file! JSON belongs to GSTIN {doc_gstin}, "
                    f"but your brand GSTIN is {norm_brand_gstin}."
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

    # Pre-verify PurchaseBillDraft inputs deterministically
    verified_bills: list[PurchaseBillResult]
    if not bills:
        verified_bills = []
    elif isinstance(bills[0], PurchaseBillDraft):
        draft_list = [b for b in bills if isinstance(b, PurchaseBillDraft)]
        batch = reconcile_purchase_bill_batch(
            draft_list,
            brand_state=brand_state,
            brand_gstin=norm_brand_gstin,
            booking_date=booking_date,
        )
        verified_bills = list(batch.bills)
    else:
        verified_bills = [b for b in bills if isinstance(b, PurchaseBillResult)]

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
        )

    # Index GSTR-2B B2B invoices by exact and relaxed key within same supplier GSTIN
    exact_index: dict[tuple[str, str], list[int]] = {}
    relaxed_index: dict[tuple[str, str], list[int]] = {}
    seen_2b_keys: set[tuple[str, str]] = set()
    duplicate_2b_indices: set[int] = set()

    for idx, inv in enumerate(gstr2b_doc.invoices):
        ctin = inv.supplier_gstin.strip().upper()
        ex_key = (ctin, _norm_exact_inv(inv.invoice_no))
        if ex_key in seen_2b_keys:
            duplicate_2b_indices.add(idx)
            _add_ex(
                exceptions,
                code="DUPLICATE_GSTR2B_INVOICE",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=_inv_tax(inv),
                narration=(
                    f"Duplicate invoice '{inv.invoice_no}' from {inv.supplier_name or ctin} "
                    "found inside GSTR-2B. Verify with your supplier so ITC is not double-counted."
                ),
                ref=inv.invoice_no,
            )
            continue
        seen_2b_keys.add(ex_key)
        exact_index.setdefault(ex_key, []).append(idx)
        rx_key = (ctin, _norm_relaxed_inv(inv.invoice_no))
        relaxed_index.setdefault(rx_key, []).append(idx)

    consumed_2b: set[int] = set()
    items: list[GSTR2BMatchItem] = []
    nudges: list[VendorWhatsAppNudge] = []

    matched_cnt = 0
    mismatch_cnt = 0
    missing_cnt = 0
    ineligible_cnt = 0
    only_2b_cnt = 0
    rcm_cnt = 0

    safe_4a5 = ZERO
    rcm_4a3 = ZERO
    at_risk_total = ZERO
    ineligible_4d1 = ZERO
    only_2b_total = ZERO

    def _pop_matching_2b(vendor_gstin: str, invoice_no: str) -> int | None:
        if not vendor_gstin or not invoice_no:
            return None
        for idx in exact_index.get((vendor_gstin, _norm_exact_inv(invoice_no)), []):
            if idx not in consumed_2b and idx not in duplicate_2b_indices:
                consumed_2b.add(idx)
                return idx
        for idx in relaxed_index.get((vendor_gstin, _norm_relaxed_inv(invoice_no)), []):
            if idx not in consumed_2b and idx not in duplicate_2b_indices:
                consumed_2b.add(idx)
                return idx
        return None

    def _has_unconsumed_2b_match(vendor_gstin: str, invoice_no: str) -> bool:
        if not vendor_gstin or not invoice_no:
            return False
        for idx in exact_index.get((vendor_gstin, _norm_exact_inv(invoice_no)), []):
            if idx not in consumed_2b and idx not in duplicate_2b_indices:
                return True
        for idx in relaxed_index.get((vendor_gstin, _norm_relaxed_inv(invoice_no)), []):
            if idx not in consumed_2b and idx not in duplicate_2b_indices:
                return True
        return False

    doc_period = gstr2b_doc.return_period.strip()
    carry_forward_set = frozenset(carry_forward_bill_ids or ())
    out_of_period_skipped = 0

    for bill in verified_bills:
        if any(e.code == "DUPLICATE_PURCHASE_BILL" for e in bill.exceptions):
            continue

        if (
            scope_to_return_period
            and _is_valid_mmyyyy(doc_period)
            and bill.invoice_date is not None
        ):
            bill_period = _bill_return_period(bill.invoice_date)
            if (
                bill_period != doc_period
                and bill.bill_id not in carry_forward_set
                and not _has_unconsumed_2b_match(bill.vendor_gstin, bill.invoice_no)
            ):
                out_of_period_skipped += 1
                continue

        books_tax = _q(bill.cgst + bill.sgst + bill.igst)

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
            blocked_idx = _pop_matching_2b(bill.vendor_gstin, bill.invoice_no)
            blocked_2b = gstr2b_doc.invoices[blocked_idx] if blocked_idx is not None else None
            _add_ex(
                exceptions,
                code="BOOK_BILL_HARD_BLOCKED",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.C,
                amount_diff=books_tax,
                narration=(
                    f"Purchase bill '{bill.invoice_no or bill.bill_id}' from "
                    f"'{bill.vendor_name or 'Unknown'}' has a hard block in your vault — fix it "
                    "before GSTR-3B filing."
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
                )
            )
            mismatch_cnt += 1
            continue

        # 2. Foreign SaaS RCM bills settle in Table 3.1(d) & 4(A)(3), NOT supplier GSTR-2B
        if bill.is_rcm:
            rcm_cnt += 1
            if bill.posted_to_ledger:
                rcm_4a3 += bill.rcm_igst_payable
                items.append(
                    GSTR2BMatchItem(
                        status=GSTR2BMatchStatus.RCM_SELF_ASSESSED,
                        supplier_gstin="FOREIGN_SAAS",
                        supplier_name=bill.vendor_name,
                        invoice_no=bill.invoice_no or bill.bill_id,
                        invoice_date=bill.invoice_date,
                        books_taxable=bill.taxable_value,
                        books_tax=bill.rcm_igst_payable,
                        safe_claimable_itc=ZERO,
                        action_required=(
                            f"Self-assessed 18% RCM IGST (Rs {bill.rcm_igst_payable}) paid in "
                            "Table 3.1(d) and claimed in Table 4(A)(3) — does not appear in GSTR-2B."
                        ),
                    )
                )
            else:
                at_risk_total += bill.rcm_igst_payable
                _add_ex(
                    exceptions,
                    code="RCM_BILL_PENDING_APPROVAL",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=bill.rcm_igst_payable,
                    narration=(
                        f"Confirm FX rate on Foreign SaaS bill '{bill.invoice_no}' "
                        f"({bill.vendor_name}) before booking Table 4(A)(3) RCM ITC."
                    ),
                    ref=bill.bill_id,
                )
                items.append(
                    GSTR2BMatchItem(
                        status=GSTR2BMatchStatus.RCM_SELF_ASSESSED,
                        supplier_gstin="FOREIGN_SAAS",
                        supplier_name=bill.vendor_name,
                        invoice_no=bill.invoice_no or bill.bill_id,
                        invoice_date=bill.invoice_date,
                        books_taxable=bill.taxable_value,
                        books_tax=bill.rcm_igst_payable,
                        at_risk_itc=bill.rcm_igst_payable,
                        action_required="Approve Foreign SaaS FX rate in Bill Vault to claim in Table 4(A)(3).",
                    )
                )
            continue

        # Pair against GSTR-2B invoice if supplier GSTIN exists
        matched_idx = _pop_matching_2b(bill.vendor_gstin, bill.invoice_no)
        g2b_inv = gstr2b_doc.invoices[matched_idx] if matched_idx is not None else None
        g2b_tax = _inv_tax(g2b_inv) if g2b_inv else ZERO
        g2b_taxable = g2b_inv.taxable_value if g2b_inv else ZERO
        g2b_name = (g2b_inv.supplier_name if g2b_inv and g2b_inv.supplier_name else bill.vendor_name)

        # 3. Sec 17(5) blocked credit or other-state CGST+SGST: NEVER claimable even if 2B shows itcavl="Y"
        if bill.sec_17_5_blocked or bill.blocked_itc > ZERO:
            ineligible_cnt += 1
            ineligible_amt = max(bill.blocked_itc, g2b_tax)
            ineligible_4d1 += ineligible_amt
            if g2b_inv is not None and g2b_inv.itc_available:
                _add_ex(
                    exceptions,
                    code="SEC_17_5_PORTAL_Y_BLOCKED",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ineligible_amt,
                    narration=(
                        f"GSTR-2B marked '{bill.invoice_no}' ({g2b_name}) as Eligible ('Y'), "
                        f"but Lemon blocked Rs {ineligible_amt} under Section 17(5) / state rules "
                        "and routed it to GSTR-3B Table 4(D)(1)."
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
                        f"Blocked Rs {ineligible_amt} safely in GSTR-3B Table 4(D)(1) — do NOT claim."
                    ),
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
                    f"Bill '{bill.invoice_no or bill.bill_id}' ({bill.vendor_name}) is still "
                    "waiting for your approval in Purchase Bill Vault — Rs "
                    f"{books_tax} ITC held back until approved."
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
                    f"Invoice {bill.invoice_no} from {bill.vendor_name} is MISSING in GSTR-2B! "
                    f"Rs {books_tax} GST credit cannot be claimed under Rule 36(4) until the "
                    "supplier files GSTR-1."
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
                )
            )
            continue

        if not g2b_inv.itc_available:
            ineligible_cnt += 1
            ineligible_4d1 += books_tax
            _add_ex(
                exceptions,
                code="GSTR2B_PORTAL_INELIGIBLE",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=books_tax,
                narration=(
                    f"GST portal blocked ITC on {bill.invoice_no} ({g2b_name})"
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
                    f"GSTR-2B flagged {bill.invoice_no} ({g2b_name}) as Reverse Charge ('Y'). "
                    "Pay GST in GSTR-3B Table 3.1(d) first before claiming in Table 4(A)(3)."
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
                    f"Tax head mismatch on {bill.invoice_no} ({g2b_name}): your bill vs GSTR-2B "
                    "disagree on IGST vs CGST+SGST. Ask supplier to amend Place of Supply."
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
                )
            )
            continue

        if tax_diff <= TOLERANCE_INR and taxable_diff <= TOLERANCE_INR:
            matched_cnt += 1
            safe_amt = min(books_tax, g2b_tax)
            safe_4a5 += safe_amt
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
                    action_required="Clean match — safe to claim 100% in GSTR-3B Table 4(A)(5).",
                )
            )
        else:
            mismatch_cnt += 1
            # CGST Rule 36(4): cap claim at the LOWER of Books and GSTR-2B
            safe_amt = min(books_tax, g2b_tax)
            safe_4a5 += safe_amt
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
                    f"Value mismatch on {bill.invoice_no} ({g2b_name}): Books Rs {books_tax} vs "
                    f"GSTR-2B Rs {g2b_tax} (variance Rs {tax_diff}). Safe claim capped at Rs {safe_amt}."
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
            ineligible_4d1 += g2b_tax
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
                    f"Unbooked Reverse Charge bill {inv.invoice_no} ({name}) found in GSTR-2B — "
                    "verify liability in Table 3.1(d) & claim in 4(A)(3)."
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
                f"Missed bill found in GSTR-2B! Invoice {inv.invoice_no} from {name} carries "
                f"Rs {g2b_tax} ITC that is missing from your Purchase Bill Vault."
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
            )
        )

    # 7. Process CDNR Credit/Debit Notes in GSTR-2B safely (Sec 16(2) & Rule 36(4))
    cdnr_adj = ZERO
    for note in gstr2b_doc.credit_debit_notes:
        n_tax = _inv_tax(note)
        ctin = note.supplier_gstin.strip().upper()
        name = note.supplier_name or ctin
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
                    )
                )
                continue
            cdnr_adj -= n_tax
            _add_ex(
                exceptions,
                code="GSTR2B_SUPPLIER_CREDIT_NOTE",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=n_tax,
                narration=(
                    f"Supplier Credit Note {note.invoice_no} from {name} reduces your "
                    f"eligible GSTR-2B ITC by Rs {n_tax}."
                ),
                ref=note.invoice_no,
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
                    action_required=f"Credit Note reduces eligible GSTR-3B ITC by Rs {n_tax}.",
                )
            )
        else:
            # Debit Note (DN): NEVER auto-claim unbooked DN directly without verifying in Books!
            if not note.itc_available:
                ineligible_cnt += 1
                ineligible_4d1 += n_tax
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
                    )
                )
            else:
                only_2b_cnt += 1
                only_2b_total += n_tax
                _add_ex(
                    exceptions,
                    code="INVOICE_ONLY_IN_GSTR2B",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=n_tax,
                    narration=(
                        f"Unbooked Supplier Debit Note {note.invoice_no} from {name} (Rs {n_tax} ITC) "
                        "found in GSTR-2B — verify & book the Debit Note in Purchase Vault before claiming."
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
                    )
                )

    net_4a5 = safe_4a5 + cdnr_adj
    net_reversal_4b = ZERO
    if net_4a5 < ZERO:
        net_reversal_4b = abs(net_4a5)
        net_4a5 = ZERO
        _add_ex(
            exceptions,
            code="NET_ITC_REVERSAL_REQUIRED",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=net_reversal_4b,
            narration=(
                f"Supplier Credit Notes exceed current-month eligible ITC by Rs {net_reversal_4b}; "
                "report net reversal in GSTR-3B Table 4(B)(2)."
            ),
            ref="CDNR",
        )

    has_block = any(e.severity == SafeEndState.HARD_INTEGRITY_BLOCK for e in exceptions)
    has_review = any(e.severity == SafeEndState.NEEDS_REVIEW for e in exceptions)
    if has_block:
        safe_end_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif has_review:
        safe_end_state = SafeEndState.NEEDS_REVIEW
    else:
        safe_end_state = SafeEndState.AUTO_VERIFIED

    if safe_end_state == SafeEndState.AUTO_VERIFIED:
        summary = (
            f"All matched cleanly! Rs {_q(net_4a5)} safe to claim in GSTR-3B Table 4(A)(5)"
            + (f" plus Rs {_q(rcm_4a3)} RCM credit in Table 4(A)(3)." if rcm_4a3 > ZERO else ".")
        )
    else:
        summary = (
            f"Safe to claim now: Rs {_q(net_4a5)} (Table 4(A)(5))"
            + (f" + Rs {_q(rcm_4a3)} Foreign RCM (Table 4(A)(3)). " if rcm_4a3 > ZERO else ". ")
            + (
                f"Rs {_q(at_risk_total)} GST credit is stuck/mismatched with suppliers, "
                if at_risk_total > ZERO
                else ""
            )
            + (
                f"Rs {_q(only_2b_total)} extra unclaimed credit found in GSTR-2B, "
                if only_2b_total > ZERO
                else ""
            )
            + (
                f"and Rs {_q(ineligible_4d1)} blocked under Sec 17(5) / Table 4(D)(1)."
                if ineligible_4d1 > ZERO
                else ""
            )
        ).strip()

    return GSTR2BReconResult(
        safe_end_state=safe_end_state,
        recipient_gstin=doc_gstin or norm_brand_gstin,
        return_period=gstr2b_doc.return_period,
        total_books_bills=max(0, len(verified_bills) - out_of_period_skipped),
        total_2b_invoices=len(gstr2b_doc.invoices),
        matched_count=matched_cnt,
        value_mismatch_count=mismatch_cnt,
        missing_in_2b_count=missing_cnt,
        ineligible_count=ineligible_cnt,
        only_in_2b_count=only_2b_cnt,
        rcm_self_assessed_count=rcm_cnt,
        safe_claimable_itc_table_4a5=_q(net_4a5),
        rcm_itc_table_4a3=_q(rcm_4a3),
        at_risk_itc_missing_or_mismatch=_q(at_risk_total),
        ineligible_itc_table_4d1=_q(ineligible_4d1),
        unbooked_only_in_2b_itc=_q(only_2b_total),
        cdnr_net_itc_adjustment=_q(cdnr_adj),
        net_itc_reversal_table_4b=_q(net_reversal_4b),
        items=tuple(items),
        whatsapp_nudges=tuple(nudges),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )
