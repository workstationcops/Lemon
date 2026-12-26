"""Deterministic Bank Statement CSV & UTR Reconciliation Engine (F11).

Pure symbolic Python + Decimal engine (zero AI/HTTP imports, zero floats):
- CSV-only reconciliation of Top-6 Indian bank statements (HDFC, ICICI, SBI, Axis, Kotak,
  IDFC First), supporting negative CC/OD opening, running, and closing balances.
- Rejects RBI Account Aggregator FIU role for pure SaaS (RBI_AA_FIU_FORBIDDEN_FOR_SAAS) and
  hard-blocks disabled live connected-banking webhook rails (LIVE_BANKING_SYNC_DISABLED).
- Verifies exact running balances and closing balances row-by-row (fail closed on tampering).
- Matches gateway, courier and marketplace payouts, vendor bills and GST challans
  (see bank_match for the rules), and routes unknown debits/credits to
  Bank_Suspense_Unclassified until founder classification.
- Splits GST-inclusive bank charges (18%) and parks unverified GST in
  Unverified_ITC_Pending_GSTR2B until matched against a validated bank GSTR-2B invoice.
- Posts every reconciled bank statement line through strict Decimal Dr == Cr Ledger.
"""

from __future__ import annotations

import re
from decimal import Decimal

from src.engine.bank_match import assign_flows
from src.engine.bank_text import (
    UNKNOWN_MONEY_IN,
    amount_differs,
    fee_gst_waiting,
    flow_label,
    matched_fx_note,
    matched_note,
    money_out_hint,
    payout_missing,
    payouts_all_missing,
    statement_summary,
    unknown_line,
)
from src.engine.gst import _is_safe_decimal, _q, validate_gstin
from src.engine.ledger import Ledger, UnbalancedVoucherError
from src.ingest.bank_csv import parse_bank_statement_csv
from src.schema import (
    BankGstr2bInvoice,
    BankMatchLine,
    BankMatchStatus,
    BankRailType,
    BankReconRequest,
    BankReconResult,
    BankStatementRow,
    ExpectedBankFlow,
    MAX_SAFE_MONEY,
    Posting,
    ReconciliationException,
    SafeEndState,
    TriageBucket,
    Voucher,
)

ZERO = Decimal("0.00")
HUNDRED = Decimal("100")
ONE_EIGHTEEN = Decimal("118")
PAYOUTS_IN_ONE_LINE = 3  # from this many, "none arrived" is said once
VALID_CLASSIFICATIONS = frozenset({"owner_drawings", "vendor_payment", "bank_charges"})
_BANK_NAME_RE = re.compile(r"(?<![A-Z])(?:BANK|HDFC|ICICI|SBI|AXIS|KOTAK|IDFC)(?:BANK)?(?![A-Z])")
_BANK_FEE_RE = re.compile(
    r"(?<![A-Z0-9])(?:CHARGES?|CHRGS?|CHGS?|FEES?|SMS|AMC|FOLIO|MAB|AMB)(?![A-Z0-9])"
)
_GST_MENTION_RE = re.compile(r"(?<![A-Z])(?:I|C|S|U)?GST(?![A-Z])")
LIVE_BANKING_DISABLED_NARRATION = (
    "Live connected-banking sync is disabled. Lemon reconciles real bank statement CSV exports "
    "(HDFC, ICICI, SBI, Axis, Kotak, IDFC First) — use rail='csv_statement_upload'."
)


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
    safe_diff = _q(amount_diff) if _is_safe_decimal(amount_diff, MAX_SAFE_MONEY) else ZERO
    exceptions.append(
        ReconciliationException(
            source="bank_recon",
            code=code,
            severity=severity,
            bucket=bucket,
            amount_diff=safe_diff,
            narration=narration,
            metadata={"ref": ref},
        )
    )


def _norm(val: str) -> str:
    return val.strip().upper()


def _is_bank_charge_narration(narration: str) -> bool:
    u = narration.upper()
    return bool(_BANK_NAME_RE.search(u)) and bool(_BANK_FEE_RE.search(u))


def _has_gst_mention(narration: str) -> bool:
    return bool(_GST_MENTION_RE.search(narration.upper()))


def _gst_split_inclusive(amount: Decimal) -> tuple[Decimal, Decimal]:
    base = _q((amount * HUNDRED) / ONE_EIGHTEEN)
    gst = _q(amount - base)
    return base, gst


def _normalize_invoice_no(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().upper())


def _reference_matches_row(reference: str, row: BankStatementRow) -> bool:
    ref_norm = _normalize_invoice_no(reference)
    if not ref_norm:
        return False
    if row.utr.strip() and ref_norm == _norm(row.utr):
        return True
    if row.txn_id.strip() and ref_norm == _norm(row.txn_id):
        return True
    narration = _norm(row.narration)
    if not narration:
        return False
    pattern = rf"(?<![A-Z0-9]){re.escape(ref_norm)}(?![A-Z0-9])"
    return bool(re.search(pattern, narration))


def _allocate_bank_charge_itc(
    gst_needed: Decimal,
    row: BankStatementRow,
    invoices: list[BankGstr2bInvoice],
    remaining_inv_gst: dict[int, Decimal],
) -> tuple[Decimal, Decimal, list[str]]:
    """Match bank-charge GST to validated bank GSTR-2B invoices (exact ref then Rule 54(2) pool)."""
    needed = _q(gst_needed)
    if needed <= ZERO:
        return ZERO, ZERO, []

    verified = ZERO
    matched_invoice_nos: list[str] = []

    def allocate(idx: int) -> None:
        nonlocal needed, verified
        if needed <= ZERO:
            return
        available = remaining_inv_gst.get(idx, ZERO)
        if available <= ZERO:
            return
        alloc = min(needed, available)
        verified = _q(verified + alloc)
        remaining_inv_gst[idx] = _q(available - alloc)
        needed = _q(needed - alloc)
        inv_no = invoices[idx].invoice_no.strip()
        if inv_no and inv_no not in matched_invoice_nos:
            matched_invoice_nos.append(inv_no)

    # Pass 1: strict reference pin, else direct invoice number match when >= 4 chars
    for idx, inv in enumerate(invoices):
        if needed <= ZERO:
            break
        reference = inv.reference.strip()
        invoice_no = inv.invoice_no.strip()
        if reference:
            matched = _reference_matches_row(reference, row)
        elif len(invoice_no) >= 4:
            matched = _reference_matches_row(invoice_no, row)
        else:
            matched = False
        if matched:
            allocate(idx)

    # Pass 2: unreferenced consolidated monthly bank GSTR-2B invoices (Rule 54(2))
    for idx, inv in enumerate(invoices):
        if needed <= ZERO:
            break
        if inv.reference.strip():
            continue
        allocate(idx)

    unverified = _q(needed)
    return _q(verified), unverified, matched_invoice_nos


def _add_missing_payouts(
    exceptions: list[ReconciliationException],
    missing: list[ExpectedBankFlow],
    *,
    found: set[str],
) -> None:
    """One exception per missing payout, or one in all when none of that kind arrived."""
    by_kind: dict[str, list[ExpectedBankFlow]] = {}
    for flow in missing:
        by_kind.setdefault(flow_label(flow), []).append(flow)
    for label, flows in by_kind.items():
        if len(flows) >= PAYOUTS_IN_ONE_LINE and label not in found:
            total = sum((_q(flow.expected_amount) for flow in flows), ZERO)
            _add_ex(
                exceptions,
                code="PAYOUTS_NOT_IN_THIS_ACCOUNT",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=total,
                narration=payouts_all_missing(label, len(flows), total),
                ref=flows[0].flow_kind,
            )
            continue
        for flow in flows:
            _add_ex(
                exceptions,
                code="EXPECTED_PAYOUT_NOT_IN_BANK",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=_q(flow.expected_amount),
                narration=payout_missing(flow),
                ref=flow.flow_id,
            )


def reconcile_bank_statement(
    req: BankReconRequest,
    *,
    banking_mode: str | None = None,
) -> BankReconResult:
    """Verify bank statement integrity, match UTRs/suspense, and post balanced Dr == Cr ledger."""
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    resolved_mode = banking_mode or "offline_csv_parser"

    if req.rail == BankRailType.RBI_ACCOUNT_AGGREGATOR_FIU:
        _add_ex(
            exceptions,
            code="RBI_AA_FIU_FORBIDDEN_FOR_SAAS",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=(
                "Pure accounting SaaS cannot directly act as an RBI Account Aggregator FIU "
                "(requires RBI/SEBI/IRDAI/PFRDA regulated license). Use CSV upload instead."
            ),
            ref="rail",
        )
        return BankReconResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            bank_name=req.bank_name.strip(),
            rail=req.rail,
            banking_mode="blocked",
            provider_host=req.provider_host,
            books_balanced=True,
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    if (
        req.rail == BankRailType.CORPORATE_CONNECTED_BANKING_WEBHOOK
        or req.execute_live
    ):
        _add_ex(
            exceptions,
            code="LIVE_BANKING_SYNC_DISABLED",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=LIVE_BANKING_DISABLED_NARRATION,
            ref="rail",
        )
        return BankReconResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            bank_name=req.bank_name.strip(),
            rail=req.rail,
            banking_mode="disabled",
            provider_host=req.provider_host,
            books_balanced=True,
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    if not _is_safe_decimal(req.opening_balance, MAX_SAFE_MONEY):
        _add_ex(
            exceptions,
            code="INVALID_OPENING_BALANCE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="Bank opening balance must be a valid Rupee figure (negative allowed for CC/OD).",
            ref="opening_balance",
        )
        return BankReconResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            bank_name=req.bank_name.strip(),
            rail=req.rail,
            banking_mode=resolved_mode,
            provider_host=req.provider_host,
            books_balanced=True,
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    if req.closing_balance is not None and not _is_safe_decimal(
        req.closing_balance, MAX_SAFE_MONEY
    ):
        _add_ex(
            exceptions,
            code="INVALID_CLOSING_BALANCE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="Bank closing balance must be a valid Rupee figure (negative allowed for CC/OD).",
            ref="closing_balance",
        )
        return BankReconResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            bank_name=req.bank_name.strip(),
            rail=req.rail,
            banking_mode=resolved_mode,
            provider_host=req.provider_host,
            books_balanced=True,
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    seen_invoice_nos: set[str] = set()
    for inv in req.bank_gstr2b_invoices:
        normalized_invoice_no = _normalize_invoice_no(inv.invoice_no)
        if not normalized_invoice_no or normalized_invoice_no in seen_invoice_nos:
            code = (
                "DUPLICATE_BANK_GSTR2B_INVOICE"
                if normalized_invoice_no and normalized_invoice_no in seen_invoice_nos
                else "INVALID_BANK_GSTR2B_INVOICE"
            )
            _add_ex(
                exceptions,
                code=code,
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    f"Duplicate bank GSTR-2B invoice number '{inv.invoice_no}' in request."
                    if code == "DUPLICATE_BANK_GSTR2B_INVOICE"
                    else "Bank GSTR-2B invoice number cannot be blank."
                ),
                ref=inv.invoice_no,
            )
            return BankReconResult(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                brand_name=req.brand_name.strip(),
                bank_name=req.bank_name.strip(),
                rail=req.rail,
                banking_mode=resolved_mode,
                provider_host=req.provider_host,
                books_balanced=True,
                exceptions=tuple(exceptions),
                plain_english_summary=exceptions[0].narration,
            )
        seen_invoice_nos.add(normalized_invoice_no)
        if (
            not validate_gstin(inv.bank_gstin.strip().upper()).valid
            or not _is_safe_decimal(inv.taxable_value, MAX_SAFE_MONEY)
            or inv.taxable_value < ZERO
            or not _is_safe_decimal(inv.gst_amount, MAX_SAFE_MONEY)
            or inv.gst_amount < ZERO
        ):
            _add_ex(
                exceptions,
                code="INVALID_BANK_GSTR2B_INVOICE",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    f"Bank GSTR-2B invoice '{inv.invoice_no}' has an invalid bank GSTIN or tax amount."
                ),
                ref=inv.invoice_no,
            )
            return BankReconResult(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                brand_name=req.brand_name.strip(),
                bank_name=req.bank_name.strip(),
                rail=req.rail,
                banking_mode=resolved_mode,
                provider_host=req.provider_host,
                books_balanced=True,
                exceptions=tuple(exceptions),
                plain_english_summary=exceptions[0].narration,
            )

    if req.statement_csv.strip():
        rows, parse_errors = parse_bank_statement_csv(req.statement_csv)
    else:
        rows = list(req.rows)
        parse_errors = [] if rows else ["No bank statement CSV or rows were provided."]

    if parse_errors:
        _add_ex(
            exceptions,
            code="BANK_CSV_PARSE_ERROR",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=parse_errors[0],
            ref="statement_csv",
        )
        return BankReconResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            bank_name=req.bank_name.strip(),
            rail=req.rail,
            banking_mode=resolved_mode,
            provider_host=req.provider_host,
            books_balanced=True,
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    # Validate row-level integrity & running balance math strictly before booking.
    seen_txns: set[str] = set()
    running_bal = _q(req.opening_balance)
    for row in rows:
        tid = row.txn_id.strip()
        if not tid:
            _add_ex(
                exceptions,
                code="EMPTY_BANK_TXN_ID",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Bank statement row cannot have a blank transaction ID.",
                ref="txn_id",
            )
            break
        if tid in seen_txns:
            _add_ex(
                exceptions,
                code="DUPLICATE_BANK_TXN_ID",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Duplicate bank transaction ID '{tid}' in statement.",
                ref=tid,
            )
            break
        seen_txns.add(tid)

        if (
            not _is_safe_decimal(row.debit, MAX_SAFE_MONEY)
            or not _is_safe_decimal(row.credit, MAX_SAFE_MONEY)
            or row.debit < ZERO
            or row.credit < ZERO
        ):
            _add_ex(
                exceptions,
                code="NEGATIVE_BANK_AMOUNT",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Bank row '{tid}' contains negative or unsafe Rupee amount.",
                ref=tid,
            )
            break

        if row.debit > ZERO and row.credit > ZERO:
            _add_ex(
                exceptions,
                code="BOTH_DEBIT_AND_CREDIT_NONZERO",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Bank row '{tid}' cannot have both Debit and Credit non-zero.",
                ref=tid,
            )
            break

        if row.debit == ZERO and row.credit == ZERO:
            _add_ex(
                exceptions,
                code="ZERO_AMOUNT_BANK_ROW",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Bank row '{tid}' has both Debit and Credit equal to Rs 0.00.",
                ref=tid,
            )
            break

        if row.balance is not None and not _is_safe_decimal(row.balance, MAX_SAFE_MONEY):
            _add_ex(
                exceptions,
                code="INVALID_BANK_BALANCE",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Bank row '{tid}' contains an unsafe running balance figure.",
                ref=tid,
            )
            break

        running_bal = _q(running_bal + _q(row.credit) - _q(row.debit))
        if row.balance is not None and _q(row.balance) != running_bal:
            _add_ex(
                exceptions,
                code="BANK_RUNNING_BALANCE_MISMATCH",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=abs(_q(row.balance) - running_bal),
                narration=(
                    f"The balance on {row.txn_date.strftime('%d %b %Y')} does not add up: "
                    f"the statement shows Rs {_q(row.balance)}, but the rows before it give "
                    f"Rs {running_bal}. A row may be missing from the file."
                ),
                ref="",
            )
            break

    if not exceptions and req.closing_balance is not None and _q(req.closing_balance) != running_bal:
        _add_ex(
            exceptions,
            code="BANK_CLOSING_BALANCE_MISMATCH",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=abs(_q(req.closing_balance) - running_bal),
            narration=(
                f"The closing balance does not add up: the statement shows "
                f"Rs {_q(req.closing_balance)}, but the rows before it give Rs {running_bal}. "
                "A row may be missing from the file."
            ),
            ref="",
        )

    if exceptions:
        return BankReconResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            bank_name=req.bank_name.strip(),
            rail=req.rail,
            banking_mode=resolved_mode,
            provider_host=req.provider_host,
            rows_processed=len(rows),
            computed_closing_balance=running_bal,
            books_balanced=True,
            exceptions=tuple(exceptions),
            plain_english_summary=f"Blocked: {exceptions[0].narration}",
        )

    # Validate founder resolutions cleanly (must target existing debit rows)
    rows_by_id = {r.txn_id.strip(): r for r in rows}
    res_map: dict[str, tuple[str, str]] = {}
    for r in req.resolutions:
        cls = r.classification.strip().lower()
        target_id = r.txn_id.strip()
        if cls not in VALID_CLASSIFICATIONS:
            _add_ex(
                exceptions,
                code="INVALID_SUSPENSE_CLASSIFICATION",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Invalid suspense classification '{r.classification}' for {target_id}.",
                ref=target_id,
            )
        elif target_id not in rows_by_id:
            _add_ex(
                exceptions,
                code="UNKNOWN_RESOLUTION_TXN_ID",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Suspense resolution references unknown bank transaction ID '{target_id}'.",
                ref=target_id,
            )
        elif _q(rows_by_id[target_id].credit) > ZERO:
            _add_ex(
                exceptions,
                code="RESOLUTION_ON_CREDIT_ROW_UNSUPPORTED",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    f"Transaction '{target_id}' is a bank deposit/credit; debit classifications "
                    "('owner_drawings', 'vendor_payment', 'bank_charges') apply only to withdrawals."
                ),
                ref=target_id,
            )
        else:
            res_map[target_id] = (cls, r.note.strip())

    if exceptions:
        return BankReconResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            bank_name=req.bank_name.strip(),
            rail=req.rail,
            banking_mode=resolved_mode,
            provider_host=req.provider_host,
            rows_processed=len(rows),
            computed_closing_balance=running_bal,
            books_balanced=True,
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    assignments = assign_flows(rows, req.expected_flows)
    consumed_flows = {match.flow.flow_id for match in assignments.values()}
    lines: list[BankMatchLine] = []
    ledger = Ledger()
    remaining_inv_gst: dict[int, Decimal] = {
        idx: _q(inv.gst_amount) for idx, inv in enumerate(req.bank_gstr2b_invoices)
    }

    total_credits = ZERO
    total_debits = ZERO
    matched_inflows = ZERO
    matched_outflows = ZERO
    unmatched_suspense_amt = ZERO
    bank_fee_itc_total = ZERO
    bank_fee_unverified_total = ZERO
    total_fx_gain_loss = ZERO
    matched_count = 0
    unmatched_count = 0

    for position, row in enumerate(rows):
        match = assignments.get(position)
        flow = match.flow if match is not None else None
        amt_exact = match is not None and match.amount_exact
        is_fx_match = flow is not None and match is not None and match.how == "fx_band"
        how = match.how if match is not None else ""
        cr = _q(row.credit)
        dr = _q(row.debit)
        total_credits += cr
        total_debits += dr

        postings: list[Posting] = []
        matched_flow_id = ""
        gst_itc = ZERO
        unverified_gst_itc = ZERO
        fx_gain_loss = ZERO

        if cr > ZERO:
            if flow is not None and amt_exact:
                matched_count += 1
                matched_inflows += cr
                matched_flow_id = flow.flow_id
                if flow.flow_kind == "cod_remittance":
                    status = BankMatchStatus.MATCHED_COD_REMITTANCE
                    contra = "Shiprocket_COD_Clearing_Asset"
                elif flow.flow_kind == "marketplace_payout":
                    status = BankMatchStatus.MATCHED_MARKETPLACE_PAYOUT
                    contra = "Marketplace_Clearing_Asset"
                else:
                    status = BankMatchStatus.MATCHED_RAZORPAY_PAYOUT
                    contra = "Razorpay_Clearing_Asset"
                note = matched_note(flow, how)
                postings = [
                    Posting(account="Bank_Account", dr=cr),
                    Posting(account=contra, cr=cr),
                ]
            elif flow is not None and not amt_exact:
                unmatched_count += 1
                unmatched_suspense_amt += cr
                matched_flow_id = flow.flow_id
                status = BankMatchStatus.UTR_AMOUNT_MISMATCH
                contra = "Bank_Suspense_Unclassified"
                diff = abs(cr - _q(flow.expected_amount))
                note = amount_differs(flow, cr)
                _add_ex(
                    exceptions,
                    code="BANK_UTR_AMOUNT_MISMATCH",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=diff,
                    narration=note,
                    ref=row.txn_id,
                )
                postings = [
                    Posting(account="Bank_Account", dr=cr),
                    Posting(account=contra, cr=cr),
                ]
            else:
                unmatched_count += 1
                unmatched_suspense_amt += cr
                status = BankMatchStatus.UNMATCHED_SUSPENSE
                contra = "Bank_Suspense_Unclassified"
                note = UNKNOWN_MONEY_IN
                _add_ex(
                    exceptions,
                    code="UNMATCHED_BANK_CREDIT",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=cr,
                    narration=unknown_line(cr, row.txn_date, row.narration, money_in=True),
                    ref=row.txn_id,
                )
                postings = [
                    Posting(account="Bank_Account", dr=cr),
                    Posting(account=contra, cr=cr),
                ]
        else:
            # Debit handling: match expected bill/challan first, then founder override, then bank charges
            tid = row.txn_id.strip()
            if flow is not None and (amt_exact or is_fx_match) and tid in res_map:
                _add_ex(
                    exceptions,
                    code="RESOLUTION_CONFLICTS_WITH_MATCHED_FLOW",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Bank row '{tid}' already matches expected payment '{flow.flow_id}' "
                        "and cannot be reclassified as suspense/drawings."
                    ),
                    ref=tid,
                )
                return BankReconResult(
                    safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                    brand_name=req.brand_name.strip(),
                    bank_name=req.bank_name.strip(),
                    rail=req.rail,
                    banking_mode=resolved_mode,
                    provider_host=req.provider_host,
                    rows_processed=len(rows),
                    computed_closing_balance=running_bal,
                    books_balanced=True,
                    exceptions=tuple(exceptions),
                    plain_english_summary=exceptions[-1].narration,
                )
            if flow is not None and (amt_exact or is_fx_match):
                matched_count += 1
                matched_outflows += dr
                matched_flow_id = flow.flow_id
                if flow.flow_kind == "tax_challan":
                    status = BankMatchStatus.MATCHED_TAX_CHALLAN
                    contra = "GST_Cash_Ledger_Payment"
                    note = matched_note(flow, how)
                    postings = [
                        Posting(account=contra, dr=dr),
                        Posting(account="Bank_Account", cr=dr),
                    ]
                elif is_fx_match and match is not None and match.fx_variance != ZERO:
                    booked_inr = _q(flow.expected_amount)
                    fx_diff = _q(dr - booked_inr)
                    status = BankMatchStatus.MATCHED_VENDOR_BILL
                    contra = "Vendor_Accounts_Payable"
                    note = matched_fx_note(flow, booked_inr, dr, fx_diff)
                    fx_gain_loss = fx_diff
                    total_fx_gain_loss = _q(total_fx_gain_loss + fx_diff)
                    if fx_diff > ZERO:
                        postings = [
                            Posting(account=contra, dr=booked_inr),
                            Posting(account="Foreign_Exchange_Gain_Loss", dr=fx_diff),
                            Posting(account="Bank_Account", cr=dr),
                        ]
                    else:
                        postings = [
                            Posting(account=contra, dr=booked_inr),
                            Posting(account="Foreign_Exchange_Gain_Loss", cr=abs(fx_diff)),
                            Posting(account="Bank_Account", cr=dr),
                        ]
                else:
                    status = BankMatchStatus.MATCHED_VENDOR_BILL
                    contra = "Vendor_Accounts_Payable"
                    note = matched_note(flow, how)
                    postings = [
                        Posting(account=contra, dr=dr),
                        Posting(account="Bank_Account", cr=dr),
                    ]
            elif tid in res_map:
                cls, cls_note = res_map[tid]
                matched_count += 1
                matched_outflows += dr
                if cls == "owner_drawings":
                    status = BankMatchStatus.CLASSIFIED_OWNER_DRAWINGS
                    contra = "Director_Drawings_Account"
                    note = cls_note or "Founder confirmed personal transfer -> booked to Owner/Director Drawings (no GST deduction)."
                    postings = [
                        Posting(account=contra, dr=dr),
                        Posting(account="Bank_Account", cr=dr),
                    ]
                elif cls == "vendor_payment":
                    status = BankMatchStatus.CLASSIFIED_VENDOR_PAYMENT
                    contra = "Vendor_Accounts_Payable"
                    note = cls_note or "Founder confirmed supplier settlement -> cleared Vendor Accounts Payable."
                    postings = [
                        Posting(account=contra, dr=dr),
                        Posting(account="Bank_Account", cr=dr),
                    ]
                else:
                    base, gst = _gst_split_inclusive(dr)
                    verified_gst, unverified_gst, matched_invs = _allocate_bank_charge_itc(
                        gst, row, req.bank_gstr2b_invoices, remaining_inv_gst
                    )
                    contra = "Bank_Charges_Expense"
                    gst_itc = verified_gst
                    unverified_gst_itc = unverified_gst
                    bank_fee_itc_total += verified_gst
                    bank_fee_unverified_total += unverified_gst
                    postings = [Posting(account="Bank_Charges_Expense", dr=base)]
                    if verified_gst > ZERO:
                        postings.append(
                            Posting(account="Input_GST_ITC_Services", dr=verified_gst)
                        )
                    if unverified_gst > ZERO:
                        postings.append(
                            Posting(account="Unverified_ITC_Pending_GSTR2B", dr=unverified_gst)
                        )
                    postings.append(Posting(account="Bank_Account", cr=dr))
                    if unverified_gst > ZERO:
                        status = BankMatchStatus.BANK_CHARGES_UNVERIFIED_ITC
                        if verified_gst > ZERO:
                            verified_part = (
                                f"Rs {verified_gst} GSTR-2B verified ITC ({', '.join(matched_invs)})"
                                if matched_invs
                                else f"Rs {verified_gst} GSTR-2B verified ITC"
                            )
                            detail = (
                                f"Classified bank charges: Rs {base} expense + {verified_part} + "
                                f"Rs {unverified_gst} GST parked in Unverified ITC pending bank GSTR-2B invoice."
                            )
                            note = f"{cls_note} {detail}" if cls_note else detail
                        else:
                            note = (
                                cls_note
                                or f"Classified bank charges: Rs {base} expense + Rs {unverified_gst} GST parked in Unverified ITC pending bank GSTR-2B invoice."
                            )
                        _add_ex(
                            exceptions,
                            code="BANK_CHARGE_ITC_PENDING_GSTR2B",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=unverified_gst,
                            narration=fee_gst_waiting(unverified_gst, row.narration),
                            ref=tid,
                        )
                    else:
                        status = BankMatchStatus.BANK_CHARGES_WITH_GST
                        base_note = (
                            cls_note
                            or f"Classified bank charges: Rs {base} expense + Rs {verified_gst} GSTR-2B verified 18% GST ITC."
                        )
                        if verified_gst > ZERO and matched_invs:
                            note = f"{base_note} Matched GSTR-2B: {', '.join(matched_invs)}."
                        else:
                            note = base_note
            elif flow is not None and not amt_exact:
                unmatched_count += 1
                unmatched_suspense_amt += dr
                matched_flow_id = flow.flow_id
                status = BankMatchStatus.UTR_AMOUNT_MISMATCH
                contra = "Bank_Suspense_Unclassified"
                diff = abs(dr - _q(flow.expected_amount))
                note = amount_differs(flow, dr)
                _add_ex(
                    exceptions,
                    code="BANK_UTR_AMOUNT_MISMATCH",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=diff,
                    narration=note,
                    ref=tid,
                )
                postings = [
                    Posting(account=contra, dr=dr),
                    Posting(account="Bank_Account", cr=dr),
                ]
            elif _is_bank_charge_narration(row.narration):
                matched_count += 1
                matched_outflows += dr
                contra = "Bank_Charges_Expense"
                if _has_gst_mention(row.narration):
                    base, gst = _gst_split_inclusive(dr)
                    verified_gst, unverified_gst, matched_invs = _allocate_bank_charge_itc(
                        gst, row, req.bank_gstr2b_invoices, remaining_inv_gst
                    )
                    gst_itc = verified_gst
                    unverified_gst_itc = unverified_gst
                    bank_fee_itc_total += verified_gst
                    bank_fee_unverified_total += unverified_gst
                    postings = [Posting(account="Bank_Charges_Expense", dr=base)]
                    if verified_gst > ZERO:
                        postings.append(
                            Posting(account="Input_GST_ITC_Services", dr=verified_gst)
                        )
                    if unverified_gst > ZERO:
                        postings.append(
                            Posting(account="Unverified_ITC_Pending_GSTR2B", dr=unverified_gst)
                        )
                    postings.append(Posting(account="Bank_Account", cr=dr))
                    if unverified_gst > ZERO:
                        status = BankMatchStatus.BANK_CHARGES_UNVERIFIED_ITC
                        if verified_gst > ZERO:
                            verified_part = (
                                f"Rs {verified_gst} GSTR-2B verified ITC ({', '.join(matched_invs)})"
                                if matched_invs
                                else f"Rs {verified_gst} GSTR-2B verified ITC"
                            )
                            note = (
                                f"Auto-detected bank charges (18% GST): Rs {base} fee + "
                                f"{verified_part} + Rs {unverified_gst} GST parked in Unverified ITC pending bank GSTR-2B invoice."
                            )
                        else:
                            note = (
                                f"Auto-detected bank charges (18% GST): Rs {base} fee + "
                                f"Rs {unverified_gst} GST parked in Unverified ITC pending bank GSTR-2B invoice."
                            )
                        _add_ex(
                            exceptions,
                            code="BANK_CHARGE_ITC_PENDING_GSTR2B",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=unverified_gst,
                            narration=fee_gst_waiting(unverified_gst, row.narration),
                            ref=tid,
                        )
                    else:
                        status = BankMatchStatus.BANK_CHARGES_WITH_GST
                        note = (
                            f"Auto-split bank charges (18% GST): Rs {base} fee + "
                            f"Rs {verified_gst} GSTR-2B verified GST ITC."
                        )
                        if verified_gst > ZERO and matched_invs:
                            note += f" Matched GSTR-2B: {', '.join(matched_invs)}."
                else:
                    status = BankMatchStatus.BANK_CHARGES_WITH_GST
                    note = f"Auto-detected bank charges Rs {dr} (no GST mention)."
                    postings = [
                        Posting(account="Bank_Charges_Expense", dr=dr),
                        Posting(account="Bank_Account", cr=dr),
                    ]
            else:
                unmatched_count += 1
                unmatched_suspense_amt += dr
                status = BankMatchStatus.UNMATCHED_SUSPENSE
                contra = "Bank_Suspense_Unclassified"
                note = money_out_hint(row.narration)
                _add_ex(
                    exceptions,
                    code="UNMATCHED_BANK_DEBIT",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=dr,
                    narration=unknown_line(dr, row.txn_date, row.narration, money_in=False),
                    ref=tid,
                )
                postings = [
                    Posting(account=contra, dr=dr),
                    Posting(account="Bank_Account", cr=dr),
                ]

        try:
            ledger.post(
                Voucher(
                    posting_date=row.txn_date,
                    purpose=f"{row.txn_id}: {row.narration or status.value}",
                    lines=tuple(postings),
                )
            )
        except UnbalancedVoucherError as exc:
            _add_ex(
                exceptions,
                code="UNBALANCED_BANK_LEDGER",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=str(exc),
                ref=row.txn_id,
            )
            return BankReconResult(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                brand_name=req.brand_name.strip(),
                bank_name=req.bank_name.strip(),
                rail=req.rail,
                banking_mode=resolved_mode,
                provider_host=req.provider_host,
                rows_processed=len(rows),
                computed_closing_balance=running_bal,
                books_balanced=False,
                exceptions=tuple(exceptions),
                plain_english_summary=str(exc),
            )

        lines.append(
            BankMatchLine(
                txn_id=row.txn_id,
                txn_date=row.txn_date,
                narration=row.narration,
                utr=row.utr,
                debit=dr,
                credit=cr,
                balance=row.balance,
                status=status,
                matched_flow_id=matched_flow_id,
                ledger_account=contra,
                gst_itc_recovered=gst_itc,
                unverified_gst_itc=unverified_gst_itc,
                fx_gain_loss=fx_gain_loss,
                plain_english_note=note,
            )
        )

    # Payouts that should be in this statement and are not.
    missing_credits = [
        fl
        for fl in req.expected_flows
        if fl.direction == "credit" and fl.must_appear and fl.flow_id not in consumed_flows
    ]
    missing_credits_amt = sum((_q(fl.expected_amount) for fl in missing_credits), ZERO)
    _add_missing_payouts(
        exceptions,
        missing_credits,
        found={flow_label(match.flow) for match in assignments.values()},
    )

    tb = tuple(ledger.trial_balance())
    dr_sum = _q(sum((p.dr for p in tb), ZERO))
    cr_sum = _q(sum((p.cr for p in tb), ZERO))
    books_balanced = dr_sum == cr_sum

    if not books_balanced:
        _add_ex(
            exceptions,
            code="UNBALANCED_TRIAL_BALANCE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=abs(dr_sum - cr_sum),
            narration="Bank ledger trial balance failed Debit == Credit verification.",
            ref="trial_balance",
        )
        safe_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif exceptions or warnings:
        safe_state = SafeEndState.NEEDS_REVIEW
    else:
        safe_state = SafeEndState.AUTO_VERIFIED

    summary = statement_summary(
        lines=len(lines),
        matched=matched_count,
        unknown=unmatched_count,
        unknown_amount=_q(unmatched_suspense_amt),
        closing=running_bal,
        missing=len(missing_credits),
        missing_amount=_q(missing_credits_amt),
        fee_gst=_q(bank_fee_unverified_total),
    )

    return BankReconResult(
        safe_end_state=safe_state,
        brand_name=req.brand_name.strip(),
        bank_name=req.bank_name.strip(),
        rail=req.rail,
        banking_mode=resolved_mode,
        provider_host=req.provider_host,
        rows_processed=len(lines),
        matched_count=matched_count,
        unmatched_suspense_count=unmatched_count,
        missing_expected_credits_count=len(missing_credits),
        total_credits_inr=_q(total_credits),
        total_debits_inr=_q(total_debits),
        matched_inflows_inr=_q(matched_inflows),
        matched_outflows_inr=_q(matched_outflows),
        unmatched_suspense_inr=_q(unmatched_suspense_amt),
        missing_expected_credits_inr=_q(missing_credits_amt),
        bank_fee_gst_itc_inr=_q(bank_fee_itc_total),
        bank_fee_unverified_gst_itc_inr=_q(bank_fee_unverified_total),
        total_fx_gain_loss_inr=_q(total_fx_gain_loss),
        computed_closing_balance=running_bal,
        vouchers_posted=len(ledger.vouchers),
        books_balanced=books_balanced,
        lines=tuple(lines),
        missing_flows=tuple(missing_credits),
        trial_balance=tb,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )
