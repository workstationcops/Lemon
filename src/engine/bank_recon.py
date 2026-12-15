"""Deterministic Connected Banking & Bank Statement UTR Reconciliation Engine (F11).

Pure symbolic Python + Decimal engine (zero AI/HTTP imports, zero floats):
- Rejects RBI Account Aggregator FIU role for pure SaaS (RBI_AA_FIU_FORBIDDEN_FOR_SAAS).
- Verifies exact running balances and closing balances row-by-row (fail closed on tampering).
- Matches Razorpay settlements & Shiprocket COD payouts by normalized UTR, vendor bills &
  GST PMT-06 challans by UTR/reference, splits GST-inclusive bank charges (18% ITC), and
  routes unknown debits/credits to Bank_Suspense_Unclassified until founder classification.
- Posts every reconciled bank statement line through strict Decimal Dr == Cr Ledger.
"""

from __future__ import annotations

import re
from decimal import Decimal

from src.engine.gst import _is_safe_decimal, _q
from src.engine.ledger import Ledger, UnbalancedVoucherError
from src.ingest.bank_csv import parse_bank_statement_csv
from src.schema import (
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
VALID_CLASSIFICATIONS = frozenset({"owner_drawings", "vendor_payment", "bank_charges"})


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
    return ("BANK" in u or "HDFC" in u or "ICICI" in u or "SBI" in u) and (
        "CHARGES" in u or "FEE" in u or "SMS" in u
    )


def _gst_split_inclusive(amount: Decimal) -> tuple[Decimal, Decimal]:
    base = _q((amount * HUNDRED) / ONE_EIGHTEEN)
    gst = _q(amount - base)
    return base, gst


def reconcile_bank_statement(
    req: BankReconRequest,
    *,
    banking_mode: str | None = None,
) -> BankReconResult:
    """Verify bank statement integrity, match UTRs/suspense, and post balanced Dr == Cr ledger."""
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    resolved_mode = banking_mode or (
        "offline_corporate_banking_sandbox"
        if req.rail == BankRailType.CORPORATE_CONNECTED_BANKING_WEBHOOK
        else "offline_csv_parser"
    )

    if req.rail == BankRailType.RBI_ACCOUNT_AGGREGATOR_FIU:
        _add_ex(
            exceptions,
            code="RBI_AA_FIU_FORBIDDEN_FOR_SAAS",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=(
                "Pure accounting SaaS cannot directly act as an RBI Account Aggregator FIU "
                "(requires RBI/SEBI/IRDAI/PFRDA regulated license). Use CSV upload or licensed "
                "corporate connected banking middleware (Decentro / RazorpayX / Perfios)."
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

    if not _is_safe_decimal(req.opening_balance, MAX_SAFE_MONEY) or req.opening_balance < ZERO:
        _add_ex(
            exceptions,
            code="INVALID_OPENING_BALANCE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="Bank opening balance must be a valid non-negative Rupee figure.",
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

        running_bal = _q(running_bal + _q(row.credit) - _q(row.debit))
        if row.balance is not None and _q(row.balance) != running_bal:
            _add_ex(
                exceptions,
                code="BANK_RUNNING_BALANCE_MISMATCH",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=abs(_q(row.balance) - running_bal),
                narration=(
                    f"Statement balance tampering/drift on row '{tid}': statement shows Rs {_q(row.balance)} "
                    f"but arithmetic running balance is Rs {running_bal}."
                ),
                ref=tid,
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
                f"Expected closing balance Rs {_q(req.closing_balance)} does not match computed closing balance Rs {running_bal}."
            ),
            ref="closing_balance",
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

    consumed_flows: set[str] = set()
    lines: list[BankMatchLine] = []
    ledger = Ledger()

    total_credits = ZERO
    total_debits = ZERO
    matched_inflows = ZERO
    matched_outflows = ZERO
    unmatched_suspense_amt = ZERO
    bank_fee_itc_total = ZERO
    matched_count = 0
    unmatched_count = 0

    def find_flow_match(row: BankStatementRow, direction: str) -> tuple[ExpectedBankFlow | None, bool]:
        amt = _q(row.credit if direction == "credit" else row.debit)
        row_utr = _norm(row.utr)
        row_narr = _norm(row.narration)

        # 1. Exact UTR match
        if row_utr:
            for fl in req.expected_flows:
                if fl.flow_id in consumed_flows or fl.direction != direction:
                    continue
                if fl.utr and _norm(fl.utr) == row_utr:
                    return fl, (_q(fl.expected_amount) == amt)

        # 2. Fallback boundary-safe reference match ONLY when either side lacks a UTR
        for fl in req.expected_flows:
            if fl.flow_id in consumed_flows or fl.direction != direction:
                continue
            fl_utr = _norm(fl.utr)
            if fl_utr and row_utr:
                continue
            ref_norm = _norm(fl.reference)
            if not ref_norm:
                continue
            pattern = rf"(?<![A-Z0-9]){re.escape(ref_norm)}(?![A-Z0-9])"
            if re.search(pattern, row_narr) and _q(fl.expected_amount) == amt:
                return fl, True

        return None, False

    for row in rows:
        cr = _q(row.credit)
        dr = _q(row.debit)
        total_credits += cr
        total_debits += dr

        postings: list[Posting] = []
        matched_flow_id = ""
        gst_itc = ZERO

        if cr > ZERO:
            flow, amt_exact = find_flow_match(row, "credit")
            if flow is not None and amt_exact:
                consumed_flows.add(flow.flow_id)
                matched_count += 1
                matched_inflows += cr
                matched_flow_id = flow.flow_id
                if flow.flow_kind == "cod_remittance":
                    status = BankMatchStatus.MATCHED_COD_REMITTANCE
                    contra = "Shiprocket_COD_Clearing_Asset"
                    note = f"Matched {flow.reference or flow.flow_id} COD payout from Shiprocket."
                else:
                    status = BankMatchStatus.MATCHED_RAZORPAY_PAYOUT
                    contra = "Razorpay_Clearing_Asset"
                    note = f"Matched {flow.reference or flow.flow_id} Razorpay net settlement."
                postings = [
                    Posting(account="Bank_Account", dr=cr),
                    Posting(account=contra, cr=cr),
                ]
            elif flow is not None and not amt_exact:
                consumed_flows.add(flow.flow_id)
                unmatched_count += 1
                unmatched_suspense_amt += cr
                matched_flow_id = flow.flow_id
                status = BankMatchStatus.UTR_AMOUNT_MISMATCH
                contra = "Bank_Suspense_Unclassified"
                diff = abs(cr - _q(flow.expected_amount))
                note = f"UTR {row.utr} matched {flow.flow_id}, but bank credited Rs {cr} vs expected Rs {_q(flow.expected_amount)}."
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
                note = "Unmatched bank credit parked in suspense for founder/CA review."
                _add_ex(
                    exceptions,
                    code="UNMATCHED_BANK_CREDIT",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=cr,
                    narration=f"Unmatched bank deposit '{row.narration}' (Rs {cr}) parked in suspense.",
                    ref=row.txn_id,
                )
                postings = [
                    Posting(account="Bank_Account", dr=cr),
                    Posting(account=contra, cr=cr),
                ]
        else:
            # Debit handling: match expected bill/challan first, then founder override, then bank charges
            tid = row.txn_id.strip()
            flow, amt_exact = find_flow_match(row, "debit")
            if flow is not None and amt_exact and tid in res_map:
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
            if flow is not None and amt_exact:
                consumed_flows.add(flow.flow_id)
                matched_count += 1
                matched_outflows += dr
                matched_flow_id = flow.flow_id
                if flow.flow_kind == "tax_challan":
                    status = BankMatchStatus.MATCHED_TAX_CHALLAN
                    contra = "GST_Cash_Ledger_Payment"
                    note = f"Matched {flow.reference or flow.flow_id} GST cash tax payment."
                else:
                    status = BankMatchStatus.MATCHED_VENDOR_BILL
                    contra = "Vendor_Accounts_Payable"
                    note = f"Matched vendor bill payment to {flow.party_name or flow.reference}."
                postings = [
                    Posting(account=contra, dr=dr),
                    Posting(account="Bank_Account", cr=dr),
                ]
            elif tid in res_map:
                if flow is not None:
                    consumed_flows.add(flow.flow_id)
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
                    status = BankMatchStatus.BANK_CHARGES_WITH_GST
                    contra = "Bank_Charges_Expense"
                    gst_itc = gst
                    bank_fee_itc_total += gst
                    note = cls_note or f"Classified bank charges: Rs {base} expense + Rs {gst} claimable 18% GST ITC."
                    postings = [
                        Posting(account="Bank_Charges_Expense", dr=base),
                        Posting(account="Input_GST_ITC_Services", dr=gst),
                        Posting(account="Bank_Account", cr=dr),
                    ]
            elif flow is not None and not amt_exact:
                consumed_flows.add(flow.flow_id)
                unmatched_count += 1
                unmatched_suspense_amt += dr
                matched_flow_id = flow.flow_id
                status = BankMatchStatus.UTR_AMOUNT_MISMATCH
                contra = "Bank_Suspense_Unclassified"
                diff = abs(dr - _q(flow.expected_amount))
                note = f"UTR {row.utr} matched {flow.flow_id}, but bank debited Rs {dr} vs expected Rs {_q(flow.expected_amount)}."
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
                status = BankMatchStatus.BANK_CHARGES_WITH_GST
                contra = "Bank_Charges_Expense"
                if "GST" in row.narration.upper():
                    base, gst = _gst_split_inclusive(dr)
                    gst_itc = gst
                    bank_fee_itc_total += gst
                    note = f"Auto-split bank charges (18% GST): Rs {base} fee + Rs {gst} claimable GST ITC."
                    postings = [
                        Posting(account="Bank_Charges_Expense", dr=base),
                        Posting(account="Input_GST_ITC_Services", dr=gst),
                        Posting(account="Bank_Account", cr=dr),
                    ]
                else:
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
                note = "Unmatched withdrawal parked in Suspense (never blindly claimed as business expense)."
                _add_ex(
                    exceptions,
                    code="UNMATCHED_BANK_DEBIT",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=dr,
                    narration=f"Unmatched withdrawal '{row.narration}' (Rs {dr}) — confirm if personal drawing or vendor bill.",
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
                plain_english_note=note,
            )
        )

    # Check expected credits that never landed in the bank statement!
    missing_credits: list[ExpectedBankFlow] = []
    missing_credits_amt = ZERO
    for fl in req.expected_flows:
        if fl.flow_id not in consumed_flows and fl.direction == "credit":
            missing_credits.append(fl)
            amt = _q(fl.expected_amount)
            missing_credits_amt += amt
            _add_ex(
                exceptions,
                code="EXPECTED_PAYOUT_NOT_IN_BANK",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=amt,
                narration=(
                    f"{fl.party_name or fl.reference} ({fl.flow_id}) of Rs {amt} is still missing from your bank statement."
                ),
                ref=fl.flow_id,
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

    if safe_state == SafeEndState.AUTO_VERIFIED:
        summary = (
            f"All {len(lines)} bank rows matched cleanly in {resolved_mode} mode; closing balance Rs {running_bal} "
            f"verified and every Rupee balanced (Dr == Cr)."
        )
    else:
        parts = []
        if unmatched_count:
            parts.append(f"{unmatched_count} unmatched bank line(s) (Rs {_q(unmatched_suspense_amt)})")
        if missing_credits:
            parts.append(f"{len(missing_credits)} expected payout(s) missing in bank (Rs {_q(missing_credits_amt)})")
        summary = (
            f"Matched {matched_count}/{len(lines)} bank lines (closing balance Rs {running_bal}). "
            + "Review needed for: "
            + ", ".join(parts or ["warnings"])
            + "."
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
