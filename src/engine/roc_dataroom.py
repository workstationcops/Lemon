"""Deterministic F13 Engine: ROC Deadline Tracker & CA Audit Data Room, Triennial DIR-3 KYC & 0%-Commission CA/CS Handoff.

Lemon tracks MCA/ROC statutory deadlines and assembles offline CA Audit Data Room packs;
it never claims live MCA V3 portal filing. Zero AI/HTTP calls and zero floats — pure Indian
corporate & professional ethics rules:
- Companies Act, 2013: INC-20A (180d, Sec 10A), ADT-1 (15d from AGM), AOC-4 (Oct 30 / OPC Sep 27),
  MGT-7A / MGT-7 (Nov 29), DPT-3 (Jun 30), MSME-1 (Apr 30 / Oct 31 + Sec 43B(h)), Board Meetings (Sec 173),
  Small Company criteria (<= Rs 10 Cr paid-up & <= Rs 100 Cr turnover per MCA Dec 2025 amendment),
  uncapped Rs 100/day Sec 403 fees
- LLP Rules, 2009: Form 11 (May 30), Form 8 (Oct 30), Rule 24(8) audit exemption (<= Rs 40L turnover & <= Rs 25L contribution)
- MCA Notification G.S.R. 943(E) (effective March 31, 2026): Triennial DIR-3 KYC (June 30 every 3 consecutive FYs)
  + 30-day event-based mobile/email/address change filing (Rs 5,000 reactivation fee)
- ICAI 13th Edition Code of Ethics (Apr 2026), ICSI, BCI Rule 36 & Companies Act Sec 144:
  0% commission, 0 referral fee, no star ratings/bidding, direct practitioner-founder engagement
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from src.paths import get_resource_root
from typing import Any

from src.schema import (
    BoardMinutesChecklistItem,
    CACSHandoffRequest,
    CACSHandoffResult,
    DataRoomDocumentItem,
    DINStatus,
    Dir3KycRequest,
    Dir3KycResult,
    DirectorKYCEvaluation,
    EntityType,
    PractitionerRole,
    ReconciliationException,
    ROCComplianceRequest,
    ROCComplianceResult,
    ROCFilingItem,
    ROCFormStatus,
    SafeEndState,
    TriageBucket,
    WorkspaceStateResponse,
)

PAISE = Decimal("0.01")
ZERO = Decimal("0.00")
DAILY_ROC_LATE_FEE = Decimal("100.00")
DIN_REACTIVATION_FEE = Decimal("5000.00")

# MCA December 2025 amendment: Small Company thresholds raised to Rs 10 Cr paid-up & Rs 100 Cr turnover.
SMALL_CO_CAPITAL_LIMIT = Decimal("100000000.00")
SMALL_CO_TURNOVER_LIMIT = Decimal("1000000000.00")
LLP_AUDIT_TURNOVER_LIMIT = Decimal("4000000.00")
LLP_AUDIT_CONTRIB_LIMIT = Decimal("2500000.00")

CIN_RE = re.compile(r"^[LU][0-9]{5}[A-Z]{2}[0-9]{4}[A-Z]{3}[0-9]{6}$")
LLPIN_RE = re.compile(r"^[A-Z]{3}-[0-9]{4}$")
DIN_RE = re.compile(r"^[0-9]{8}$")
ICAI_MEM_RE = re.compile(r"^[0-9]{6}$")
ICSI_MEM_RE = re.compile(r"^(ACS|FCS)[0-9]{4,6}$")

ROOT = get_resource_root()
SAMPLE_ROC_PATH = ROOT / "datasets" / "sample_roc" / "fy2025_26_roc_bundle.json"


def _q(val: Decimal) -> Decimal:
    return val.quantize(PAISE, rounding=ROUND_HALF_UP)


def load_sample_roc_bundle() -> dict[str, Any]:
    """Load FY 2025-26 ROC, DIR-3 KYC & 0%-commission CA/CS handoff presets."""
    return json.loads(SAMPLE_ROC_PATH.read_text(encoding="utf-8"))


def _validate_cin_llpin(entity_type: EntityType, raw_id: str) -> str | None:
    cleaned = raw_id.strip().upper()
    if not cleaned:
        return None
    if entity_type in {EntityType.PRIVATE_LIMITED, EntityType.OPC}:
        if not CIN_RE.match(cleaned):
            return (
                f"CIN '{raw_id}' is invalid: expected 21-char format like 'U14101MH2025PTC412345'."
            )
    elif entity_type == EntityType.LLP:
        if not LLPIN_RE.match(cleaned):
            return f"LLPIN '{raw_id}' is invalid: expected format like 'AAB-4821'."
    return None


def _compute_filing_status(
    *,
    filed: bool,
    due_date: date,
    as_of_date: date,
    soon_window_days: int = 30,
) -> tuple[ROCFormStatus, int | None, int]:
    if filed:
        return ROCFormStatus.FILED, (due_date - as_of_date).days, 0
    diff = (due_date - as_of_date).days
    if diff < 0:
        return ROCFormStatus.OVERDUE, diff, abs(diff)
    if diff <= soon_window_days:
        return ROCFormStatus.DUE_SOON, diff, 0
    return ROCFormStatus.UPCOMING, diff, 0


def evaluate_roc_compliance(req: ROCComplianceRequest) -> ROCComplianceResult:
    """Evaluate MCA/ROC filings, Sec 403 uncapped Rs 100/day fees, LLP Rule 24 & minutes."""
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    if (
        req.paid_up_capital_inr < ZERO
        or req.turnover_inr < ZERO
        or req.llp_contribution_inr < ZERO
        or req.msme_overdue_45d_amount_inr < ZERO
    ):
        exceptions.append(
            ReconciliationException(
                source="roc_engine",
                code="NEGATIVE_ROC_FINANCIAL_VALUE",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Capital, turnover, LLP contribution, and MSME overdue amounts must be >= Rs 0.00.",
            )
        )

    if req.director_count < 1:
        exceptions.append(
            ReconciliationException(
                source="roc_engine",
                code="INVALID_DIRECTOR_OR_PARTNER_COUNT",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="At least 1 director or designated partner is required.",
            )
        )

    if req.board_meetings_held_in_cy < 0:
        exceptions.append(
            ReconciliationException(
                source="roc_engine",
                code="NEGATIVE_MEETING_COUNT",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Board meetings count cannot be negative.",
            )
        )

    if req.incorporation_date > req.as_of_date:
        exceptions.append(
            ReconciliationException(
                source="roc_engine",
                code="FUTURE_INCORPORATION_DATE_BLOCK",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    f"Incorporation date ({req.incorporation_date.isoformat()}) cannot be after "
                    f"evaluation date ({req.as_of_date.isoformat()})."
                ),
            )
        )

    cin_err = _validate_cin_llpin(req.entity_type, req.cin_or_llpin)
    if cin_err:
        exceptions.append(
            ReconciliationException(
                source="roc_engine",
                code="INVALID_CIN_OR_LLPIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=cin_err,
            )
        )

    if req.agm_date is not None and req.agm_date < req.fy_end_date:
        exceptions.append(
            ReconciliationException(
                source="roc_engine",
                code="AGM_BEFORE_FY_END_BLOCK",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="AGM date cannot be earlier than the Financial Year end date.",
            )
        )

    if exceptions:
        return ROCComplianceResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            entity_type=req.entity_type,
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    if req.entity_type in {EntityType.PROPRIETORSHIP, EntityType.PARTNERSHIP}:
        msg = (
            f"MCA / ROC annual filings do not apply to a {req.entity_type.value.replace('_', ' ')} — "
            "no Form AOC-4, MGT-7A, INC-20A, or DIR-3 KYC is required."
        )
        return ROCComplianceResult(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            brand_name=req.brand_name.strip(),
            entity_type=req.entity_type,
            roc_applicable=False,
            plain_english_summary=msg,
        )

    filings: list[ROCFilingItem] = []
    minutes_checklist: list[BoardMinutesChecklistItem] = []
    total_late_fee = ZERO
    overdue_count = 0

    existed_in_fy = req.incorporation_date <= req.fy_end_date

    if req.entity_type == EntityType.LLP:
        audit_req = (
            req.turnover_inr > LLP_AUDIT_TURNOVER_LIMIT
            or req.llp_contribution_inr > LLP_AUDIT_CONTRIB_LIMIT
        )
        if audit_req:
            audit_msg = (
                f"LLP Rule 24(8) Audit Required: Turnover (Rs {req.turnover_inr}) exceeds Rs 40L "
                f"or contribution (Rs {req.llp_contribution_inr}) exceeds Rs 25L — appoint a CA before filing Form 8."
            )
            warnings.append(audit_msg)

        if existed_in_fy:
            f11_due = date(req.fy_end_date.year, 5, 30)
            f11_st, f11_rem, f11_ov = _compute_filing_status(
                filed=req.llp_form11_filed, due_date=f11_due, as_of_date=req.as_of_date
            )
            f11_fee = _q(Decimal(f11_ov) * DAILY_ROC_LATE_FEE) if f11_ov > 0 else ZERO
            if f11_st == ROCFormStatus.OVERDUE:
                overdue_count += 1
                total_late_fee = _q(total_late_fee + f11_fee)
                msg = (
                    f"LLP Form 11 (Annual Return) overdue by {f11_ov} days (due {f11_due.isoformat()}): "
                    f"Rs {f11_fee} uncapped Rs 100/day penalty accrued."
                )
                warnings.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="roc_engine",
                        code="LLP_FORM11_OVERDUE",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=f11_fee,
                        narration=msg,
                    )
                )
            elif f11_st == ROCFormStatus.DUE_SOON:
                msg = f"LLP Form 11 due in {f11_rem} days ({f11_due.isoformat()}) — file to avoid uncapped Rs 100/day penalty."
                warnings.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="roc_engine",
                        code="LLP_FORM11_DUE_SOON",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=ZERO,
                        narration=msg,
                    )
                )
            filings.append(
                ROCFilingItem(
                    form_code="Form 11 (LLP)",
                    title="LLP Annual Return (Partners & Contribution)",
                    due_date=f11_due,
                    days_remaining=f11_rem,
                    overdue_days=f11_ov,
                    status=f11_st,
                    accrued_additional_fee_inr=f11_fee,
                    penalty_note="Uncapped Rs 100/day per defaulting LLP",
                    law_reference="LLP Act Sec 35 & Rule 25",
                    plain_english_action="File within 60 days of FY close (May 30 every year).",
                )
            )

            f8_due = date(req.fy_end_date.year, 10, 30)
            f8_st, f8_rem, f8_ov = _compute_filing_status(
                filed=req.llp_form8_filed, due_date=f8_due, as_of_date=req.as_of_date
            )
            f8_fee = _q(Decimal(f8_ov) * DAILY_ROC_LATE_FEE) if f8_ov > 0 else ZERO
            if f8_st == ROCFormStatus.OVERDUE:
                overdue_count += 1
                total_late_fee = _q(total_late_fee + f8_fee)
                msg = (
                    f"LLP Form 8 (Statement of Account & Solvency) overdue by {f8_ov} days "
                    f"(due {f8_due.isoformat()}): Rs {f8_fee} uncapped Rs 100/day penalty accrued."
                )
                warnings.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="roc_engine",
                        code="LLP_FORM8_OVERDUE",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=f8_fee,
                        narration=msg,
                    )
                )
            elif f8_st == ROCFormStatus.DUE_SOON:
                msg = f"LLP Form 8 due in {f8_rem} days ({f8_due.isoformat()})."
                warnings.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="roc_engine",
                        code="LLP_FORM8_DUE_SOON",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=ZERO,
                        narration=msg,
                    )
                )
            filings.append(
                ROCFilingItem(
                    form_code="Form 8 (LLP)",
                    title="Statement of Account & Solvency",
                    due_date=f8_due,
                    days_remaining=f8_rem,
                    overdue_days=f8_ov,
                    status=f8_st,
                    accrued_additional_fee_inr=f8_fee,
                    penalty_note="Uncapped Rs 100/day penalty; CA audit exempt if turnover <= Rs 40L & contribution <= Rs 25L",
                    law_reference="LLP Act Sec 34 & Rule 24(8)",
                    plain_english_action=(
                        "Audit exempt under Rule 24(8) — self-sign by 2 Designated Partners + certify via CA/CS."
                        if not audit_req
                        else "Mandatory CA audit required before Form 8 filing."
                    ),
                )
            )

        minutes_checklist = [
            BoardMinutesChecklistItem(
                item_code="LLP-AGR",
                title="Executed LLP Agreement & Supplementary Deeds (Form 3)",
                required=True,
                status="ready",
                law_reference="LLP Act Sec 23",
                plain_english_note="Verify profit-sharing ratios and capital clauses match Tally/books.",
            ),
            BoardMinutesChecklistItem(
                item_code="LLP-SOL",
                title="Partner Solvency Declaration (Signed Before Oct 30)",
                required=True,
                status="ready" if req.llp_form8_filed else "attention_needed",
                law_reference="LLP Rule 24(8)",
                plain_english_note="Signed by at least 2 Designated Partners confirming ability to pay debts.",
            ),
            BoardMinutesChecklistItem(
                item_code="LLP-AUD",
                title="LLP Rule 24 Audit Exemption Eligibility Memo",
                required=True,
                status="exempt" if not audit_req else "ready",
                law_reference="LLP Rules, 2009 Rule 24(8)",
                plain_english_note=(
                    f"Exempt from statutory audit (Turnover Rs {req.turnover_inr} <= Rs 40L and Contribution Rs {req.llp_contribution_inr} <= Rs 25L)."
                    if not audit_req
                    else "Statutory audit mandatory (turnover > Rs 40L or contribution > Rs 25L)."
                ),
            ),
        ]

        has_review = bool(exceptions)
        final_state = SafeEndState.NEEDS_REVIEW if has_review else SafeEndState.AUTO_VERIFIED
        summary = (
            f"Clean LLP Compliance ({'Audit Exempt under Rule 24' if not audit_req else 'Audit Required'}): "
            f"All due LLP forms filed cleanly, Rs {total_late_fee} accrued late fees."
            if final_state == SafeEndState.AUTO_VERIFIED
            else f"LLP ROC Action Needed: {overdue_count} overdue form(s), Rs {total_late_fee} uncapped late fee."
        )
        return ROCComplianceResult(
            safe_end_state=final_state,
            brand_name=req.brand_name.strip(),
            entity_type=req.entity_type,
            roc_applicable=True,
            is_small_company=False,
            llp_statutory_audit_required=audit_req,
            annual_return_form="Form 11 (LLP)",
            total_accrued_late_fee_inr=total_late_fee,
            overdue_forms_count=overdue_count,
            filings=tuple(filings),
            minutes_checklist=tuple(minutes_checklist),
            warnings=tuple(warnings),
            exceptions=tuple(exceptions),
            plain_english_summary=summary,
        )

    # Companies Act, 2013 (Private Limited / OPC)
    is_small = req.entity_type == EntityType.OPC or (
        not req.is_holding_or_subsidiary
        and req.paid_up_capital_inr <= SMALL_CO_CAPITAL_LIMIT
        and req.turnover_inr <= SMALL_CO_TURNOVER_LIMIT
    )
    annual_form = "MGT-7A" if is_small else "MGT-7"

    # 1. INC-20A (Commencement of Business — 180 days from incorporation)
    inc20a_due = req.incorporation_date + timedelta(days=180)
    inc_st, inc_rem, inc_ov = _compute_filing_status(
        filed=req.inc20a_filed,
        due_date=inc20a_due,
        as_of_date=req.as_of_date,
        soon_window_days=45,
    )
    inc_days_rem_out = None if req.inc20a_filed else inc_rem
    if inc_st == ROCFormStatus.OVERDUE:
        overdue_count += 1
        msg = (
            f"CRITICAL — Form INC-20A Unfiled ({inc_ov} days past 180-day deadline of {inc20a_due.isoformat()}): "
            "Company cannot legally borrow or commence business! Sec 10A(2) penalty is Rs 50,000 on company + "
            "Rs 1,000/day on directors (up to Rs 1L, 50% Sec 446B relief for Small Co/OPC) + risk of ROC strike-off (Sec 248)."
        )
        warnings.append(msg)
        exceptions.append(
            ReconciliationException(
                source="roc_engine",
                code="INC20A_OVERDUE_CRITICAL",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=Decimal("50000.00"),
                narration=msg,
            )
        )
    elif inc_st == ROCFormStatus.DUE_SOON:
        msg = (
            f"Form INC-20A due in {inc_rem} days ({inc20a_due.isoformat()}): Deposit paid-up share capital "
            "into company bank account & file INC-20A immediately."
        )
        warnings.append(msg)
        exceptions.append(
            ReconciliationException(
                source="roc_engine",
                code="INC20A_DUE_SOON",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=msg,
            )
        )
    filings.append(
        ROCFilingItem(
            form_code="INC-20A",
            title="Declaration of Commencement of Business (180 Days)",
            due_date=inc20a_due,
            days_remaining=inc_rem,
            overdue_days=inc_ov,
            status=inc_st,
            accrued_additional_fee_inr=ZERO,
            penalty_note="Sec 10A(2): Rs 50,000 company + Rs 1,000/day officer (Sec 446B halves adjudication penalties for Small Co/OPC)",
            law_reference="Companies Act Sec 10A & Rule 23A",
            plain_english_action="Ensure bank statement shows subscription money received before filing INC-20A.",
        )
    )

    # 2. ADT-1 (Auditor Appointment — 15 days from AGM)
    if existed_in_fy:
        agm_eff = req.agm_date or date(req.fy_end_date.year, 9, 30)
        adt_due = agm_eff + timedelta(days=15)
        adt_st, adt_rem, adt_ov = _compute_filing_status(
            filed=req.adt1_filed, due_date=adt_due, as_of_date=req.as_of_date
        )
        if adt_st == ROCFormStatus.OVERDUE:
            overdue_count += 1
            msg = f"Form ADT-1 (Auditor Appointment) is overdue since {adt_due.isoformat()} — file via MCA V3."
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="roc_engine",
                    code="ROC_ADT1_OVERDUE",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )
        filings.append(
            ROCFilingItem(
                form_code="ADT-1",
                title="Notice of Appointment of Statutory Auditor",
                due_date=adt_due,
                days_remaining=adt_rem,
                overdue_days=adt_ov,
                status=adt_st,
                accrued_additional_fee_inr=ZERO,
                penalty_note="Sec 139(1): 15 days from AGM (First auditor ADT-1 optional unless MCA notice)",
                law_reference="Companies Act Sec 139(1)",
                plain_english_action="Attach Sec 141 eligibility & independence letter from your Statutory CA.",
            )
        )

        # 3. AOC-4 (Financial Statements — Oct 30 Pvt Ltd, Sep 27 OPC)
        aoc4_due = (
            date(req.fy_end_date.year, 9, 27)
            if req.entity_type == EntityType.OPC
            else (req.agm_date + timedelta(days=30) if req.agm_date else date(req.fy_end_date.year, 10, 30))
        )
        aoc_st, aoc_rem, aoc_ov = _compute_filing_status(
            filed=req.aoc4_filed, due_date=aoc4_due, as_of_date=req.as_of_date
        )
        aoc_fee = _q(Decimal(aoc_ov) * DAILY_ROC_LATE_FEE) if aoc_ov > 0 else ZERO
        if aoc_st == ROCFormStatus.OVERDUE:
            overdue_count += 1
            total_late_fee = _q(total_late_fee + aoc_fee)
            msg = (
                f"Form AOC-4 overdue by {aoc_ov} days (due {aoc4_due.isoformat()}): "
                f"Rs {aoc_fee} uncapped Rs 100/day additional filing fee accrued (Sec 403 fees are NOT halved by Sec 446B!)."
            )
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="roc_engine",
                    code="ROC_AOC4_OVERDUE_UNCAPPED_FEE",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=aoc_fee,
                    narration=msg,
                )
            )
        elif aoc_st == ROCFormStatus.DUE_SOON:
            msg = f"Form AOC-4 due in {aoc_rem} days ({aoc4_due.isoformat()})."
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="roc_engine",
                    code="ROC_AOC4_DUE_SOON",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )
        filings.append(
            ROCFilingItem(
                form_code="AOC-4",
                title="Annual Financial Statements & Board Report",
                due_date=aoc4_due,
                days_remaining=aoc_rem,
                overdue_days=aoc_ov,
                status=aoc_st,
                accrued_additional_fee_inr=aoc_fee,
                penalty_note="Sec 403 Uncapped Rs 100/day additional fee (NO maximum cap; NOT reduced by Sec 446B)",
                law_reference="Companies Act Sec 137 & Sec 403",
                plain_english_action="File signed Balance Sheet, P&L, Audit Report & Board Report.",
            )
        )

        # 4. MGT-7A (Small Co / OPC) vs MGT-7 (Non-Small) — Nov 29 (60 days from Sep 30)
        mgt_due = (
            req.agm_date + timedelta(days=60)
            if req.agm_date
            else date(req.fy_end_date.year, 11, 29)
        )
        mgt_st, mgt_rem, mgt_ov = _compute_filing_status(
            filed=req.mgt7_filed, due_date=mgt_due, as_of_date=req.as_of_date
        )
        mgt_fee = _q(Decimal(mgt_ov) * DAILY_ROC_LATE_FEE) if mgt_ov > 0 else ZERO
        if mgt_st == ROCFormStatus.OVERDUE:
            overdue_count += 1
            total_late_fee = _q(total_late_fee + mgt_fee)
            msg = (
                f"Form {annual_form} overdue by {mgt_ov} days (due {mgt_due.isoformat()}): "
                f"Rs {mgt_fee} uncapped Rs 100/day additional fee accrued."
            )
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="roc_engine",
                    code="ROC_MGT7_OVERDUE_UNCAPPED_FEE",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=mgt_fee,
                    narration=msg,
                )
            )
        elif mgt_st == ROCFormStatus.DUE_SOON:
            msg = f"Form {annual_form} due in {mgt_rem} days ({mgt_due.isoformat()})."
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="roc_engine",
                    code="ROC_MGT7_DUE_SOON",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )
        filings.append(
            ROCFilingItem(
                form_code=annual_form,
                title=f"Annual Return ({'Small Co / OPC Abridged' if is_small else 'Standard Company'})",
                due_date=mgt_due,
                days_remaining=mgt_rem,
                overdue_days=mgt_ov,
                status=mgt_st,
                accrued_additional_fee_inr=mgt_fee,
                penalty_note="Sec 403 Uncapped Rs 100/day additional fee",
                law_reference="Companies Act Sec 92 & Sec 403",
                plain_english_action="File shareholding pattern & director attendance summary.",
            )
        )

        # 5. DPT-3 (June 30)
        if req.has_loans_advances_or_exempt_deposits:
            dpt_due = date(req.fy_end_date.year, 6, 30)
            dpt_st, dpt_rem, dpt_ov = _compute_filing_status(
                filed=req.dpt3_filed, due_date=dpt_due, as_of_date=req.as_of_date
            )
            if dpt_st == ROCFormStatus.OVERDUE:
                overdue_count += 1
                msg = f"Form DPT-3 overdue since {dpt_due.isoformat()} for loans/advances on balance sheet."
                warnings.append(msg)
                exceptions.append(
                    ReconciliationException(
                        source="roc_engine",
                        code="ROC_DPT3_OVERDUE",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=ZERO,
                        narration=msg,
                    )
                )
            filings.append(
                ROCFilingItem(
                    form_code="DPT-3",
                    title="Return of Deposits & Exempted Loans/Advances",
                    due_date=dpt_due,
                    days_remaining=dpt_rem,
                    overdue_days=dpt_ov,
                    status=dpt_st,
                    accrued_additional_fee_inr=ZERO,
                    penalty_note="Rule 16 & 21: Rs 5,000 + Rs 500/day continuing default penalty",
                    law_reference="Companies (Acceptance of Deposits) Rules Rule 16",
                    plain_english_action="Report director loans, customer advances >365d, or bank limits.",
                )
            )

    # 6. MSME-1 (Half-yearly: Oct-Mar due Apr 30; Apr-Sep due Oct 31)
    if req.msme_overdue_45d_amount_inr > ZERO:
        msme_due = (
            date(req.as_of_date.year, 10, 31)
            if req.as_of_date.month >= 11
            else date(req.as_of_date.year, 4, 30)
        )
        msme_st, msme_rem, msme_ov = _compute_filing_status(
            filed=req.msme1_filed, due_date=msme_due, as_of_date=req.as_of_date
        )
        if not req.msme1_filed:
            msg = (
                f"Form MSME-1 Required (Rs {req.msme_overdue_45d_amount_inr} unpaid > 45 days to Micro/Small vendors): "
                "ROC Sec 405 reporting mandatory (penalty Rs 20,000 + Rs 1,000/day, halved under Sec 446B for Small Co) "
                "AND unpaid year-end MSME dues risk Income Tax disallowance under Sec 43B(h)!"
            )
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="roc_engine",
                    code="MSME1_OVERDUE_OR_REQUIRED_45DAY",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=_q(req.msme_overdue_45d_amount_inr),
                    narration=msg,
                )
            )
            if msme_st == ROCFormStatus.OVERDUE:
                overdue_count += 1
        filings.append(
            ROCFilingItem(
                form_code="MSME-1",
                title="Half-Yearly Return for Micro/Small Vendor Dues > 45 Days",
                due_date=msme_due,
                days_remaining=msme_rem,
                overdue_days=msme_ov,
                status=msme_st,
                accrued_additional_fee_inr=ZERO,
                penalty_note="Sec 405(4): Rs 20,000 + Rs 1,000/day + Income Tax Sec 43B(h) expense disallowance",
                law_reference="Companies Act Sec 405 & IT Act Sec 43B(h)",
                plain_english_action="Clear overdue fabric/packaging Udyam Micro/Small vendor bills or disclose in MSME-1.",
            )
        )

    # 7. Board Meetings & Statutory Minutes Checklist (Sec 173 & Sec 118)
    is_single_dir_opc = req.entity_type == EntityType.OPC and req.director_count == 1
    min_bm_required = 0 if is_single_dir_opc else (2 if is_small else 4)
    bm_ok = is_single_dir_opc or req.board_meetings_held_in_cy >= min_bm_required
    if not bm_ok:
        msg = (
            f"Sec 173 Board Meeting Shortfall: Held {req.board_meetings_held_in_cy} meeting(s), "
            f"minimum required is {min_bm_required}/year ({'1 per half-year for Small Co' if is_small else '4 per year <=120d gap'})."
        )
        warnings.append(msg)
        exceptions.append(
            ReconciliationException(
                source="roc_engine",
                code="BOARD_MEETINGS_SHORTFALL_SEC173",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=msg,
            )
        )

    minutes_checklist = [
        BoardMinutesChecklistItem(
            item_code="MIN-BM",
            title=f"Board Meeting Minutes ({req.board_meetings_held_in_cy}/{min_bm_required} required)",
            required=not is_single_dir_opc,
            status="exempt" if is_single_dir_opc else ("ready" if bm_ok else "attention_needed"),
            law_reference="Companies Act Sec 173 & SS-1",
            plain_english_note=(
                "Single-director OPC is exempt from holding Board meetings (only enter decisions in Minutes Book)."
                if is_single_dir_opc
                else f"Keep signed minutes within 30 days of each meeting ({'1 per half-year, >=90d gap' if is_small else '4 per year, <=120d gap'})."
            ),
        ),
        BoardMinutesChecklistItem(
            item_code="MIN-AGM",
            title="Annual General Meeting (AGM) / OPC Member Resolution",
            required=True,
            status="exempt" if req.entity_type == EntityType.OPC else ("ready" if req.aoc4_filed else "attention_needed"),
            law_reference="Companies Act Sec 96 & SS-2",
            plain_english_note=(
                "OPC is exempt from AGM — record financial statement adoption resolution in Minutes Book by Sep 27."
                if req.entity_type == EntityType.OPC
                else "Hold AGM by Sep 30 (new companies within 9 months of first FY end) to approve accounts."
            ),
        ),
        BoardMinutesChecklistItem(
            item_code="MIN-MBP1",
            title="Director Interest Disclosure (Form MBP-1 & DIR-8)",
            required=True,
            status="ready",
            law_reference="Companies Act Sec 184 & 164(2)",
            plain_english_note="Collect signed MBP-1 & DIR-8 at the first Board meeting of every Financial Year.",
        ),
        BoardMinutesChecklistItem(
            item_code="MIN-REG",
            title="Statutory Registers (MGT-1 Members & Directors Register)",
            required=True,
            status="ready",
            law_reference="Companies Act Sec 88 & Sec 170",
            plain_english_note="Keep updated Shareholding & Related-Party (MBP-4) registers in the Data Room.",
        ),
    ]

    final_state = SafeEndState.NEEDS_REVIEW if exceptions else SafeEndState.AUTO_VERIFIED
    if final_state == SafeEndState.AUTO_VERIFIED:
        summary = (
            f"ROC Deadline Tracker & CA Audit Data Room: all MCA/ROC deadlines clean for "
            f"{req.brand_name.strip()} ({annual_form}, "
            f"{'Small Co/OPC' if is_small else 'Standard Pvt Ltd'}): Rs 0.00 late fee, "
            "Board/Minutes checklist complete. Lemon tracks deadlines and prepares offline packs only; "
            "it does not file forms on MCA V3."
        )
    else:
        summary = (
            f"ROC Deadline Tracker & CA Audit Data Room alerts for {req.brand_name.strip()}: "
            f"{overdue_count} overdue filing(s), Rs {total_late_fee} accrued Sec 403 uncapped "
            f"Rs 100/day fee, and {len(exceptions)} alert(s) to clear. Lemon does not file live "
            "MCA V3 forms — share the CA Audit Pack ZIP with your independent CA or CS."
        )

    return ROCComplianceResult(
        safe_end_state=final_state,
        brand_name=req.brand_name.strip(),
        entity_type=req.entity_type,
        roc_applicable=True,
        is_small_company=is_small,
        llp_statutory_audit_required=False,
        annual_return_form=annual_form,
        inc20a_days_remaining=inc_days_rem_out,
        total_accrued_late_fee_inr=total_late_fee,
        overdue_forms_count=overdue_count,
        filings=tuple(filings),
        minutes_checklist=tuple(minutes_checklist),
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )


# ---------------------------------------------------------------------------
# Pillar 2: Triennial DIR-3 KYC (MCA G.S.R. 943(E), eff. March 31, 2026)
# ---------------------------------------------------------------------------


def evaluate_dir3_kyc(req: Dir3KycRequest) -> Dir3KycResult:
    """Audit triennial DIR-3 KYC (due June 30 every 3 consecutive FYs) + 30-day contact updates."""
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    if not req.directors:
        exceptions.append(
            ReconciliationException(
                source="dir3_kyc_engine",
                code="EMPTY_DIRECTORS_LIST",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="At least one Director / Designated Partner DIN record is required.",
            )
        )
        return Dir3KycResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            as_of_date=req.as_of_date,
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    seen_dins: set[str] = set()
    evals: list[DirectorKYCEvaluation] = []
    total_fee = ZERO
    overdue_cnt = 0

    for d in req.directors:
        din_clean = d.din.strip()
        if not DIN_RE.match(din_clean):
            exceptions.append(
                ReconciliationException(
                    source="dir3_kyc_engine",
                    code="INVALID_DIN_FORMAT",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"DIN '{d.din}' for '{d.director_name}' must be strictly 8 numeric digits.",
                )
            )
            continue
        if din_clean in seen_dins:
            exceptions.append(
                ReconciliationException(
                    source="dir3_kyc_engine",
                    code="DUPLICATE_DIN",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Duplicate DIN '{din_clean}' provided.",
                )
            )
            continue
        seen_dins.add(din_clean)

        if not (2006 <= d.last_kyc_fy_end_year <= 2100):
            exceptions.append(
                ReconciliationException(
                    source="dir3_kyc_engine",
                    code="INVALID_KYC_FY_YEAR",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Last KYC FY year ({d.last_kyc_fy_end_year}) must be between 2006 and 2100.",
                )
            )
            continue

        if d.contact_or_address_changed_date is not None and d.contact_or_address_changed_date > req.as_of_date:
            exceptions.append(
                ReconciliationException(
                    source="dir3_kyc_engine",
                    code="FUTURE_CONTACT_CHANGE_DATE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Director '{d.director_name}' contact change date cannot be in the future.",
                )
            )
            continue

        changed_date = d.contact_or_address_changed_date
        next_tri_due = date(d.last_kyc_fy_end_year + 3, 6, 30)
        ev_due = (
            changed_date + timedelta(days=30)
            if (changed_date is not None and not d.event_update_filed)
            else None
        )

        fee = ZERO
        if d.din_status == DINStatus.DEACTIVATED_NON_FILING:
            st = ROCFormStatus.OVERDUE
            fee = DIN_REACTIVATION_FEE
            overdue_cnt += 1
            msg = (
                f"DIN {din_clean} ({d.director_name}) is DEACTIVATED due to non-filing: "
                "pay Rs 5,000 MCA reactivation fee + file DIR-3 KYC Web immediately."
            )
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="dir3_kyc_engine",
                    code="DIN_DEACTIVATED_5000_FEE",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=fee,
                    narration=msg,
                )
            )
            note = msg
        elif ev_due is not None and changed_date is not None and req.as_of_date > ev_due:
            st = ROCFormStatus.OVERDUE
            fee = DIN_REACTIVATION_FEE
            overdue_cnt += 1
            ov_days = (req.as_of_date - ev_due).days
            msg = (
                f"DIN {din_clean} ({d.director_name}): Mobile/Email/Address changed on "
                f"{changed_date.isoformat()} — missed the 30-day G.S.R. 943(E) "
                f"DIR-3 KYC Web event cutoff ({ev_due.isoformat()}) by {ov_days} days! Risks Rs 5,000 deactivation fee."
            )
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="dir3_kyc_engine",
                    code="DIR3_EVENT_30DAY_OVERDUE",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=fee,
                    narration=msg,
                )
            )
            note = msg
        elif req.as_of_date > next_tri_due:
            st = ROCFormStatus.OVERDUE
            fee = DIN_REACTIVATION_FEE
            overdue_cnt += 1
            msg = (
                f"DIN {din_clean} ({d.director_name}): Triennial DIR-3 KYC overdue since "
                f"{next_tri_due.isoformat()} — Rs 5,000 fee applies to reactivate DIN."
            )
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="dir3_kyc_engine",
                    code="DIR3_TRIENNIAL_KYC_OVERDUE",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=fee,
                    narration=msg,
                )
            )
            note = msg
        elif ev_due is not None and (ev_due - req.as_of_date).days <= 15:
            st = ROCFormStatus.DUE_SOON
            rem = (ev_due - req.as_of_date).days
            msg = (
                f"DIN {din_clean} ({d.director_name}): File 30-day DIR-3 KYC Web update within {rem} days "
                f"(by {ev_due.isoformat()}) for mobile/email/address change."
            )
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="dir3_kyc_engine",
                    code="DIR3_EVENT_30DAY_DUE_SOON",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )
            note = msg
        elif (next_tri_due - req.as_of_date).days <= 45:
            st = ROCFormStatus.DUE_SOON
            rem = (next_tri_due - req.as_of_date).days
            msg = f"DIN {din_clean} ({d.director_name}): Triennial DIR-3 KYC Web due in {rem} days ({next_tri_due.isoformat()})."
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="dir3_kyc_engine",
                    code="DIR3_TRIENNIAL_DUE_SOON",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )
            note = msg
        else:
            st = ROCFormStatus.UPCOMING
            note = (
                f"Active Approved DIN. Under MCA G.S.R. 943(E) triennial rule, next routine KYC "
                f"is only due {next_tri_due.isoformat()} (or within 30 days of any mobile/email/address change)."
            )

        total_fee = _q(total_fee + fee)
        evals.append(
            DirectorKYCEvaluation(
                din=din_clean,
                director_name=d.director_name.strip(),
                role=d.role.strip(),
                next_triennial_due_date=next_tri_due,
                event_30day_due_date=ev_due,
                status=st,
                reactivation_fee_exposure_inr=fee,
                plain_english_note=note,
            )
        )

    if any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exceptions):
        return Dir3KycResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            as_of_date=req.as_of_date,
            directors_checked=len(evals),
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    final_state = SafeEndState.NEEDS_REVIEW if exceptions else SafeEndState.AUTO_VERIFIED
    summary = (
        f"All {len(evals)} Director DIN(s) active & compliant under G.S.R. 943(E) triennial rule (Rs 0.00 fee exposure)."
        if final_state == SafeEndState.AUTO_VERIFIED
        else f"DIR-3 KYC Attention Needed: {overdue_cnt} director DIN(s) at risk / overdue (Rs {total_fee} Rs 5,000-per-DIN reactivation exposure)."
    )
    return Dir3KycResult(
        safe_end_state=final_state,
        brand_name=req.brand_name.strip(),
        as_of_date=req.as_of_date,
        directors_checked=len(evals),
        overdue_or_deactivated_count=overdue_cnt,
        total_reactivation_fee_exposure_inr=total_fee,
        evaluations=tuple(evals),
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )


# ---------------------------------------------------------------------------
# Pillar 3: 0%-Commission Direct CA/CS Data Room Handoff
# ---------------------------------------------------------------------------


def build_ca_cs_data_room_handoff(
    req: CACSHandoffRequest,
    workspace_state: WorkspaceStateResponse | None = None,
) -> CACSHandoffResult:
    """Assemble CA/CS Data Room bundle while strictly enforcing ICAI 13th Ed, ICSI, BCI & Sec 144."""
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    p_name = req.practitioner_name.strip()
    scope = req.engagement_scope.strip()
    fy_lbl = req.fy_label.strip()
    mem_no = req.practitioner_membership_no.strip().upper()

    if not p_name or not scope or not fy_lbl:
        exceptions.append(
            ReconciliationException(
                source="ca_cs_handoff",
                code="MISSING_HANDOFF_METADATA",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Practitioner name, engagement scope, and FY label cannot be blank.",
            )
        )

    if req.platform_commission_pct < ZERO or req.referral_fee_inr < ZERO:
        exceptions.append(
            ReconciliationException(
                source="ca_cs_handoff",
                code="NEGATIVE_FEE_VALUE",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Platform commission or referral fee cannot be negative.",
            )
        )

    cin_err = _validate_cin_llpin(req.entity_type, req.cin_or_llpin)
    if cin_err:
        exceptions.append(
            ReconciliationException(
                source="ca_cs_handoff",
                code="INVALID_CIN_OR_LLPIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=cin_err,
            )
        )

    # Validate Membership Number when provided
    if mem_no:
        if req.practitioner_role in {PractitionerRole.STATUTORY_AUDITOR_CA, PractitionerRole.TAX_CA_ADVISOR}:
            if not ICAI_MEM_RE.match(mem_no):
                exceptions.append(
                    ReconciliationException(
                        source="ca_cs_handoff",
                        code="INVALID_PRACTITIONER_MEMBERSHIP_NO",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=f"ICAI CA Membership No '{req.practitioner_membership_no}' must be strictly 6 digits (e.g. '148920').",
                    )
                )
        elif req.practitioner_role == PractitionerRole.PRACTISING_CS:
            if not ICSI_MEM_RE.match(mem_no):
                exceptions.append(
                    ReconciliationException(
                        source="ca_cs_handoff",
                        code="INVALID_PRACTITIONER_MEMBERSHIP_NO",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=f"ICSI Membership No '{req.practitioner_membership_no}' must look like 'ACS12345' or 'FCS9876'.",
                    )
                )
        elif req.practitioner_role == PractitionerRole.IP_TRADEMARK_ADVOCATE:
            if len(mem_no) < 5:
                exceptions.append(
                    ReconciliationException(
                        source="ca_cs_handoff",
                        code="INVALID_PRACTITIONER_MEMBERSHIP_NO",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration="Bar Council / IP Agent registration ID must be at least 5 characters.",
                    )
                )

    ethics_compliant = True
    sec144_independent = True

    if req.platform_commission_pct > ZERO or req.referral_fee_inr > ZERO:
        ethics_compliant = False
        exceptions.append(
            ReconciliationException(
                source="ca_cs_handoff",
                code="ICAI_COMMISSION_PROHIBITION_BLOCK",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=req.referral_fee_inr if req.referral_fee_inr > ZERO else req.platform_commission_pct,
                narration=(
                    "Blocked by ICAI Code of Ethics (13th Ed, April 2026), ICSI & BCI Rule 36: "
                    "Lemon CANNOT charge any commission, percentage revenue-share, or referral fee "
                    "on CA, CS, or Advocate engagements (platform fee must be strictly 0%)."
                ),
            )
        )

    if (
        req.includes_star_ratings_or_rankings
        or req.includes_public_bidding_or_discount_ads
        or req.lemon_collects_professional_fee
        or not req.direct_engagement_and_billing
    ):
        ethics_compliant = False
        exceptions.append(
            ReconciliationException(
                source="ca_cs_handoff",
                code="PROFESSIONAL_SOLICITATION_OR_ESCROW_BLOCK",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    "Blocked by ICAI / BCI Solicitation Rules: No star ratings, rankings, public bidding, "
                    "discount ads, or platform fee escrow allowed — founders engage and pay the practitioner directly."
                ),
            )
        )

    if (
        req.practitioner_role == PractitionerRole.STATUTORY_AUDITOR_CA
        and req.same_firm_provides_bookkeeping_and_audit
    ):
        sec144_independent = False
        exceptions.append(
            ReconciliationException(
                source="ca_cs_handoff",
                code="SEC_144_AUDITOR_INDEPENDENCE_VIOLATION",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    "Blocked by Companies Act Section 144(a): Your Statutory Auditor CANNOT be the same "
                    "firm/partner preparing monthly bookkeeping — keep Lemon's GSTP/bookkeeping strictly separated."
                ),
            )
        )

    if any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exceptions):
        return CACSHandoffResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            entity_type=req.entity_type,
            fy_label=fy_lbl,
            practitioner_name=p_name,
            practitioner_role=req.practitioner_role,
            practitioner_membership_no=mem_no,
            ethics_compliant=ethics_compliant,
            auditor_independent_sec144=sec144_independent,
            platform_commission_inr=ZERO,
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    verified_cnt = 0
    pending_cnt = 0
    audit_cnt = 0
    ws_attached = workspace_state is not None
    if workspace_state is not None:
        verified_cnt = len(workspace_state.verified_bills)
        pending_cnt = len(workspace_state.pending_bills)
        audit_cnt = len(workspace_state.audit_events)
        if pending_cnt > 0:
            msg = (
                f"Workspace has {pending_cnt} unapproved purchase bill(s) awaiting founder confirmation — "
                "approve or clear them in Feature F06 before your CA finalizes the Statutory Audit."
            )
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="ca_cs_handoff",
                    code="DATA_ROOM_HAS_PENDING_BILLS",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )

    docs = (
        DataRoomDocumentItem(
            doc_code="DR-01",
            title="Balanced Double-Entry Trial Balance & Tally Prime XML Pack",
            category="Books & Accounting",
            ready=True,
            plain_english_note=f"Exact Decimal Dr == Cr vouchers ({verified_cnt} verified bills attached)." if ws_attached else "Standard Data Room ledger template ready.",
        ),
        DataRoomDocumentItem(
            doc_code="DR-02",
            title="GSTR-1, GSTR-2B Reconciliation & GSTR-3B Working Pack",
            category="Indirect Tax (GST)",
            ready=True,
            plain_english_note="Includes Table 12 HSN summary, Sec 17(5) register, and Sec 52 TCS reconciliation.",
        ),
        DataRoomDocumentItem(
            doc_code="DR-03",
            title="Purchase Bill Vault & Sec 194C / Foreign RCM Working",
            category="Bills & TDS",
            ready=pending_cnt == 0,
            plain_english_note="All bills verified cleanly." if pending_cnt == 0 else f"{pending_cnt} bill(s) still awaiting founder confirmation.",
        ),
        DataRoomDocumentItem(
            doc_code="DR-04",
            title="ROC Deadline Tracker & CA Audit Data Room — MCA/ROC Annual Filings & Board/AGM Minutes Register",
            category="Corporate & Secretarial",
            ready=True,
            plain_english_note=(
                "Tracks INC-20A, AOC-4, MGT-7A/Form 11/8 deadlines, MBP-1, Sec 173 minutes & "
                "Sec 403 fee exposure and packages the offline CA Audit Data Room. "
                "Lemon does NOT perform live MCA V3 portal filing."
            ),
        ),
        DataRoomDocumentItem(
            doc_code="DR-05",
            title="Director DIN Roster & G.S.R. 943(E) Triennial DIR-3 KYC Log",
            category="Director KYC",
            ready=True,
            plain_english_note="Tracks 3-year KYC cycle (June 30) and 30-day contact change compliance.",
        ),
        DataRoomDocumentItem(
            doc_code="DR-06",
            title="0%-Commission Direct Engagement & Sec 144 Independence Letter",
            category="Ethics & Independence",
            ready=True,
            plain_english_note="Confirms direct billing between brand and practitioner with zero platform commission.",
        ),
    )

    attestations = (
        "ICAI 13th Ed (Apr 2026), ICSI & BCI Rule 36: Platform charges Rs 0.00 commission & Rs 0.00 referral fee.",
        "Direct Engagement: Brand engages and pays practitioner directly with zero fee escrow or star rankings.",
        "Companies Act Sec 144 Independence: Bookkeeping/GSTP preparation strictly separated from Statutory Audit.",
    )

    seed = json.dumps(
        {
            "brand_name": req.brand_name.strip(),
            "entity_type": req.entity_type.value,
            "cin_or_llpin": req.cin_or_llpin.strip().upper(),
            "fy_label": fy_lbl,
            "practitioner_name": p_name,
            "practitioner_role": req.practitioner_role.value,
            "practitioner_membership_no": mem_no,
            "verified_cnt": verified_cnt,
            "pending_cnt": pending_cnt,
            "audit_cnt": audit_cnt,
        },
        sort_keys=True,
    )
    bundle_sha256 = hashlib.sha256(seed.encode("utf-8")).hexdigest()

    final_state = SafeEndState.NEEDS_REVIEW if exceptions else SafeEndState.AUTO_VERIFIED
    summary = (
        f"ROC Deadline Tracker & CA Audit Data Room ready for {p_name} ({fy_lbl}): "
        f"100% ICAI/Sec 144 compliant, Rs 0.00 commission, direct billing, "
        f"checksum {bundle_sha256[:16]}... Offline pack only — Lemon does not file forms on MCA V3."
        if final_state == SafeEndState.AUTO_VERIFIED
        else (
            "ROC Deadline Tracker & CA Audit Data Room packaged with Rs 0.00 commission, "
            f"but {pending_cnt} unapproved bill(s) in F06 need confirmation before final CA sign-off. "
            "Lemon does not file forms directly on MCA V3 — share the verified ZIP with your CA/CS."
        )
    )

    return CACSHandoffResult(
        safe_end_state=final_state,
        brand_name=req.brand_name.strip(),
        entity_type=req.entity_type,
        fy_label=fy_lbl,
        practitioner_name=p_name,
        practitioner_role=req.practitioner_role,
        practitioner_membership_no=mem_no,
        ethics_compliant=True,
        auditor_independent_sec144=True,
        platform_commission_inr=ZERO,
        workspace_books_attached=ws_attached,
        workspace_verified_bills_count=verified_cnt,
        workspace_pending_bills_count=pending_cnt,
        workspace_audit_events_count=audit_cnt,
        bundle_sha256=bundle_sha256,
        documents=docs,
        ethics_attestations=attestations,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )
