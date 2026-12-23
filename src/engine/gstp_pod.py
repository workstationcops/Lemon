"""Deterministic Salaried 2-GSTP Pod Workbench & Shopify Policy 1.2.1 Isolation Engine.

Pure symbolic Python + Decimal engine (zero AI/HTTP imports, zero floats):
- Shopify Policy 1.2.1 billing isolation (Tier 1 App Store ONLY uses Shopify Billing API;
  zero Razorpay links or Tier 2 paywalls inside embedded Shopify App views).
- Salaried 2-GSTP Pod staffing ladder (15 / 27 / 55 brands per pod), exact crunch-week
  hours & gross margin model (Rs 5,999 healthy vs Rs 1,999 Bench Accounting trap).
- Statutory scope firewall (CGST Rule 83(8), ICAI 13th Ed Apr 2026, BCI Rule 36,
  Companies Act Sec 144 auditor independence, and CGST Rule 26(1) DSC mandate).
"""

from __future__ import annotations

from decimal import Decimal

from src.engine.gst import _is_safe_decimal, _q
from src.schema import (
    BillingRail,
    BillingSurface,
    GSTPPodEconomics,
    GSTPPodRequest,
    GSTPPodResult,
    GSTPPodTaskAuditItem,
    MAX_SAFE_MONEY,
    PlanTier,
    PodTaskType,
    Policy121CheckRequest,
    Policy121CheckResult,
    ReconciliationException,
    SafeEndState,
    TriageBucket,
)

ZERO = Decimal("0.00")
HUNDRED = Decimal("100")

ALLOWED_POD_TASKS: dict[PodTaskType, tuple[str, str]] = {
    PodTaskType.MONTHLY_BOOKKEEPING_BANK_RECON: (
        "CGST Rule 83(8) & Bookkeeping Ops",
        "Permitted inside Salaried 2-GSTP Pod (separate from statutory auditor under Sec 144).",
    ),
    PodTaskType.GST_RETURN_PREP_GSTR1_3B: (
        "CGST Rule 83(8) GSTP Scope",
        "GSTP prepares the GSTR-1 / 1A / 3B files; they are uploaded on gst.gov.in (Pvt Ltd/LLP Director signs via own DSC).",
    ),
    PodTaskType.IMS_VENDOR_RECONCILIATION: (
        "CGST Rule 83(8) & GSTN IMS Workflow",
        "Permitted inside Pod: tracks supplier 2B/IMS status & issues WhatsApp follow-ups before the 14th.",
    ),
    PodTaskType.TDS_194C_26Q_PREP: (
        "Income Tax Sec 194C & Form 140 (earlier Form 26Q) Prep",
        "Permitted inside Pod: computes monthly 2% Meta India TDS & prepares Form 140 (earlier Form 26Q)/Form 131 (earlier Form 16A) working files.",
    ),
    PodTaskType.REG01_DOC_PREFLIGHT_ASSIST: (
        "CGST Rule 83(8) & CBIC Inst. 03/2025",
        "Permitted on REG-01 Doc Panel (founder still clears Aadhaar OTP / CAPTCHA / GSK personally).",
    ),
}

BLOCKED_POD_TASKS: dict[PodTaskType, tuple[str, str, str]] = {
    PodTaskType.STATUTORY_AUDIT_SIGNOFF: (
        "Companies Act Sec 144(a) & ICAI Chartered Accountants Act",
        "Rs 0-Commission Direct Practicing CA Data Room",
        "Blocked: Section 144 legally bars bookkeeping staff/GSTPs from signing statutory audits; route to independent practicing CA billing client directly.",
    ),
    PodTaskType.UDIN_CERTIFICATE: (
        "ICAI UDIN Mandate & Exclusive CA Practice Rules",
        "Rs 0-Commission Direct Practicing CA Data Room",
        "Blocked: UDIN certificates can ONLY be issued by a practicing Chartered Accountant — never by a non-CA GSTP.",
    ),
    PodTaskType.ROC_FORM_ATTESTATION: (
        "ICAI / ICSI MCA21 Certification Rules",
        "Rs 0-Commission Direct CA/CS Data Room",
        "Blocked: AOC-4 / MGT-7A / Form 8 statutory attestations require a practicing CA or CS DSC and UDIN.",
    ),
    PodTaskType.GST_DSC_PROXY_SIGNING: (
        "CGST Rule 26(1) DSC Rule",
        "Director / Designated Partner Own Class 3 USB DSC",
        "Blocked: Companies, OPCs & LLPs CANNOT sign non-Nil GST returns with a GSTP's DSC — the Director or Designated Partner must sign personally.",
    ),
    PodTaskType.MARKETPLACE_STAR_RATING_OR_COMMISSION: (
        "ICAI 13th Ed (Apr 2026) & BCI Rule 36",
        "Zero-Commission Direct Data Room (No Solicitation)",
        "Blocked: Star ratings, bidding, lead-fee commissions, and fee comparison marketplaces for CAs/Advocates violate ICAI 13th Ed & BCI Rule 36.",
    ),
}


def _add_ex(
    exceptions: list[ReconciliationException],
    *,
    source: str,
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
            source=source,
            code=code,
            severity=severity,
            bucket=bucket,
            amount_diff=safe_diff,
            narration=narration,
            metadata={"ref": ref},
        )
    )


def check_policy_1_2_1_isolation(req: Policy121CheckRequest) -> Policy121CheckResult:
    """Enforce Shopify App Store Policy 1.2.1 billing separation strictly."""
    exceptions: list[ReconciliationException] = []
    violations: list[str] = []

    if not _is_safe_decimal(req.plan_price_inr, MAX_SAFE_MONEY) or req.plan_price_inr < ZERO:
        _add_ex(
            exceptions,
            source="policy_121",
            code="INVALID_PLAN_PRICE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="Plan price must be a non-negative Rupee figure.",
            ref="plan_price_inr",
        )
        return Policy121CheckResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            compliant=False,
            surface=req.surface,
            plan_tier=req.plan_tier,
            billing_rail=req.billing_rail,
            violations=("Invalid plan price.",),
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    if req.surface == BillingSurface.SHOPIFY_EMBEDDED_APP:
        if req.plan_tier != PlanTier.TIER_1_SAAS:
            violations.append(
                "Shopify App Store embedded app must list ONLY Tier 1 SaaS (never sell Tier 2 Managed Bookkeeping inside Shopify App)."
            )
        if req.billing_rail != BillingRail.SHOPIFY_BILLING_API:
            violations.append(
                "Shopify embedded app charges MUST go through Shopify Billing API (external Razorpay checkout is forbidden under Policy 1.2.1)."
            )
        if req.has_external_razorpay_link:
            violations.append(
                "Detected external Razorpay link inside Shopify App view — strictly prohibited by Shopify Policy 1.2.1."
            )
        if req.gates_app_features_on_tier2:
            violations.append(
                "Detected Shopify app feature paywall tied to external Tier 2 retainer — violates Policy 1.2.1."
            )
    else:
        if req.billing_rail == BillingRail.SHOPIFY_BILLING_API:
            violations.append(
                "Direct Web B2B contracts cannot bill via Shopify Billing API; use Razorpay Direct INR."
            )
        if req.has_external_razorpay_link and req.plan_tier == PlanTier.TIER_1_SAAS:
            # Fine on Direct Web, just clear note
            pass

    if violations:
        _add_ex(
            exceptions,
            source="policy_121",
            code="SHOPIFY_POLICY_1_2_1_VIOLATION",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=violations[0],
            ref="policy_1_2_1",
        )
        return Policy121CheckResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            compliant=False,
            surface=req.surface,
            plan_tier=req.plan_tier,
            billing_rail=req.billing_rail,
            violations=tuple(violations),
            exceptions=tuple(exceptions),
            plain_english_summary=f"Policy 1.2.1 Block: {violations[0]}",
        )

    price = _q(req.plan_price_inr)
    if req.billing_rail == BillingRail.SHOPIFY_BILLING_API:
        rate_frac = (
            Decimal("0.044") if req.shopify_partner_under_1m_usd else Decimal("0.194")
        )
        rate_pct = _q(rate_frac * HUNDRED)
        gst_msg = "0% GST Export of Services under LUT (Form GST RFD-11) with Shopify FIRC."
    else:
        rate_frac = Decimal("0.02")
        rate_pct = Decimal("2.00")
        gst_msg = "18% domestic forward-charge GST (SAC 998221) on direct Indian B2B contract."

    fee_inr = _q(price * rate_frac)
    return Policy121CheckResult(
        safe_end_state=SafeEndState.AUTO_VERIFIED,
        compliant=True,
        surface=req.surface,
        plan_tier=req.plan_tier,
        billing_rail=req.billing_rail,
        billing_fee_rate_pct=rate_pct,
        estimated_billing_fee_inr=fee_inr,
        gst_treatment=gst_msg,
        violations=(),
        exceptions=(),
        plain_english_summary=(
            f"Compliant Policy 1.2.1 setup: {req.surface.value} bills {req.plan_tier.value} via "
            f"{req.billing_rail.value} ({rate_pct}% fee = Rs {fee_inr}). {gst_msg}"
        ),
    )


def evaluate_gstp_pod(req: GSTPPodRequest) -> GSTPPodResult:
    """Audit 2-GSTP Pod staffing, crunch-week hours, Rs 5,999 unit economics & legal task firewall."""
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    total_brands = req.standard_tier2_brands + req.scale_multistate_brands
    if total_brands <= 0:
        _add_ex(
            exceptions,
            source="gstp_pod",
            code="ZERO_POD_BRANDS",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="Pod workload must include at least 1 active brand.",
            ref="total_brands",
        )

    if (
        not _is_safe_decimal(req.tier2_monthly_price_inr, MAX_SAFE_MONEY)
        or req.tier2_monthly_price_inr <= ZERO
    ):
        _add_ex(
            exceptions,
            source="gstp_pod",
            code="INVALID_TIER2_PRICE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="Tier 2 monthly plan price must be greater than Rs 0.00.",
            ref="tier2_monthly_price_inr",
        )

    if exceptions:
        return GSTPPodResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            pod_name=req.pod_name,
            economics=GSTPPodEconomics(),
            exceptions=tuple(exceptions),
            plain_english_summary=exceptions[0].narration,
        )

    # 1. Legal & Regulatory Scope Firewall (CGST Rule 83(8) / ICAI / BCI / Sec 144 / Rule 26(1))
    task_audits: list[GSTPPodTaskAuditItem] = []
    blocked_tasks = 0
    seen_tasks: set[PodTaskType] = set()
    for t in req.assigned_tasks:
        if t in seen_tasks:
            continue
        seen_tasks.add(t)
        if t in ALLOWED_POD_TASKS:
            auth, reason = ALLOWED_POD_TASKS[t]
            task_audits.append(
                GSTPPodTaskAuditItem(
                    task=t,
                    allowed_in_gstp_pod=True,
                    statutory_authority=auth,
                    escalation_target="Salaried 2-GSTP Pod",
                    plain_english_reason=reason,
                )
            )
        else:
            blocked_tasks += 1
            auth, target, reason = BLOCKED_POD_TASKS[t]
            task_audits.append(
                GSTPPodTaskAuditItem(
                    task=t,
                    allowed_in_gstp_pod=False,
                    statutory_authority=auth,
                    escalation_target=target,
                    plain_english_reason=reason,
                )
            )
            _add_ex(
                exceptions,
                source="gstp_pod",
                code="STATUTORY_SCOPE_VIOLATION",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=reason,
                ref=t.value,
            )

    # 2. Exact Crunch-Week Staffing & Loaded Payroll Model
    req_hours = _q(
        Decimal(req.standard_tier2_brands) * Decimal("1.65")
        + Decimal(req.scale_multistate_brands) * Decimal("2.40")
    )

    if total_brands <= 15 and req_hours <= Decimal("58.50"):
        pods_allocated = 1
        staffing_stage = "Pilot Stage (1 Mid GSTP)"
        gstp_count = 1
        jr_count = 0
        qa_fte = Decimal("0.00")
        loaded_payroll = Decimal("44800.00")
        avail_hours = Decimal("58.50")
    elif total_brands <= 27 and req_hours <= Decimal("58.50"):
        pods_allocated = 1
        staffing_stage = "Growth Stage (1 Mid GSTP + 1 Jr Bookkeeper)"
        gstp_count = 1
        jr_count = 1
        qa_fte = Decimal("0.00")
        loaded_payroll = Decimal("72960.00")
        avail_hours = Decimal("58.50")
    else:
        pods_allocated = max(1, (total_brands - 1) // 55 + 1)
        staffing_stage = f"Resilient 2-GSTP Pod x{pods_allocated} (Zero Single-Point-of-Failure)"
        gstp_count = 2 * pods_allocated
        jr_count = 1 * pods_allocated
        qa_fte = _q(Decimal("0.25") * Decimal(pods_allocated))
        loaded_payroll = _q(Decimal("137635.00") * Decimal(pods_allocated))
        avail_hours = _q(Decimal("117.00") * Decimal(pods_allocated))

    utilization_pct = _q((req_hours * HUNDRED) / avail_hours)
    price = _q(req.tier2_monthly_price_inr)
    billing_fee = _q(price * Decimal("0.02"))
    tech_cogs = Decimal("265.00")
    support_cogs = Decimal("250.00")
    labor_cogs = _q(loaded_payroll / Decimal(total_brands))
    total_cogs = _q(billing_fee + tech_cogs + labor_cogs + support_cogs)
    gross_profit = _q(price - total_cogs)
    gross_margin_pct = _q((gross_profit * HUNDRED) / price)

    economics = GSTPPodEconomics(
        total_brands=total_brands,
        pods_allocated=pods_allocated,
        staffing_stage=staffing_stage,
        gstp_headcount=gstp_count,
        junior_bookkeeper_headcount=jr_count,
        sr_qa_fte=qa_fte,
        loaded_pod_payroll_inr=loaded_payroll,
        required_crunch_hours=req_hours,
        available_crunch_hours=avail_hours,
        crunch_utilization_pct=utilization_pct,
        tier2_price_inr=price,
        billing_fee_per_brand_inr=billing_fee,
        tech_cogs_per_brand_inr=tech_cogs,
        labor_cogs_per_brand_inr=labor_cogs,
        support_cogs_per_brand_inr=support_cogs,
        total_cogs_per_brand_inr=total_cogs,
        gross_profit_per_brand_inr=gross_profit,
        gross_margin_pct=gross_margin_pct,
    )

    if utilization_pct > Decimal("85.00"):
        _add_ex(
            exceptions,
            source="gstp_pod",
            code="POD_CRUNCH_CAPACITY_OVERLOAD",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=ZERO,
            narration=(
                f"Pod crunch-week load is {utilization_pct}% ({req_hours}h / {avail_hours}h across 9 filing days). "
                "Spin up an extra 2-GSTP Pod before onboarding more brands to avoid 11th/20th filing bottlenecks."
            ),
            ref="utilization_pct",
        )
        warnings.append(exceptions[-1].narration)

    if gross_margin_pct < Decimal("30.00"):
        if price < Decimal("5999.00"):
            margin_msg = (
                f"At Rs {price}/mo vs Rs {total_cogs} COGS/brand, gross margin drops to {gross_margin_pct}% "
                "(Bench Accounting negative-margin trap). Keep Tier 2 pricing at >= Rs 5,999/mo."
            )
        else:
            margin_msg = (
                f"At Rs {price}/mo with partial pod fill ({total_brands} brands on Rs {loaded_payroll} pod payroll = "
                f"Rs {total_cogs} COGS/brand), gross margin is {gross_margin_pct}% — scales to ~47.7% GM once pod reaches ~55 brands."
            )
        _add_ex(
            exceptions,
            source="gstp_pod",
            code="LOW_GROSS_MARGIN_BENCH_TRAP",
            severity=SafeEndState.NEEDS_REVIEW,
            bucket=TriageBucket.C,
            amount_diff=_q(total_cogs - price) if total_cogs > price else ZERO,
            narration=margin_msg,
            ref="tier2_monthly_price_inr",
        )
        warnings.append(exceptions[-1].narration)

    pending_action_cnt = sum(
        1
        for b in req.brand_queue
        if b.director_dsc_pending or _q(b.unmatched_bank_suspense_inr) > ZERO or b.ims_risk_count > 0
    )
    ca_escalated_cnt = sum(1 for b in req.brand_queue if b.escalate_to_ca)

    if pending_action_cnt > 0:
        warnings.append(
            f"{pending_action_cnt} brand(s) in crunch-week queue still have pending Bank Suspense, IMS risks, or Director Class 3 DSC sign-off."
        )

    has_hard = any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exceptions)
    if has_hard:
        safe_state = SafeEndState.HARD_INTEGRITY_BLOCK
        summary = f"Blocked: {exceptions[0].narration}"
    elif exceptions or warnings:
        safe_state = SafeEndState.NEEDS_REVIEW
        summary = (
            f"{staffing_stage}: {total_brands} brand(s) @ {utilization_pct}% crunch load, "
            f"Rs {gross_profit}/brand GP ({gross_margin_pct}% GM). {warnings[0]}"
        )
    else:
        safe_state = SafeEndState.AUTO_VERIFIED
        summary = (
            f"Healthy Pod: {staffing_stage} handling {total_brands} brand(s) at {utilization_pct}% crunch load "
            f"with Rs {gross_profit}/brand GP ({gross_margin_pct}% GM) and zero statutory boundary issues."
        )

    return GSTPPodResult(
        safe_end_state=safe_state,
        pod_name=req.pod_name,
        economics=economics,
        task_audits=tuple(task_audits),
        brand_queue=tuple(req.brand_queue),
        blocked_tasks_count=blocked_tasks,
        pending_action_brands_count=pending_action_cnt,
        ca_escalated_brands_count=ca_escalated_cnt,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )
