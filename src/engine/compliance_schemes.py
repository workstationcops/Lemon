"""Deterministic Compliance Calendar, Regulatory Alerts & Honest Govt Schemes Engine.

Pure symbolic Decimal engine (zero AI/HTTP imports, zero float literals or float() calls):
- Builds entity-, state-, and turnover-aware Indian statutory calendars:
  * GST monthly vs QRMP Group 1 (22nd) vs Group 2 (24th) & GSTR-9/9C
  * Annual Export LUT (Form GST RFD-11) before March 31
  * Income Tax Rule 30 TDS deposits (7th, and April 30 for March), Form 26Q/140 & Form 16A/131
  * Advance Tax & ITR (Jul 31 non-audit vs Oct 31 audit/company)
  * Entity-aware ROC / MCA (Pvt Ltd vs OPC 180-day Sep 27 AOC-4 vs LLP Rule 24)
- Evaluates ledger-triggered 2025-2026 Indian D2C regulatory alerts with optional workspace hydration
- Evaluates 7 government schemes with strict honesty (Sole Prop TM/DPIIT exclusions,
  Pure Trader NIC 47912 IPR/43B(h) exclusions, Medium MSME exclusions, Sec 80-IAC reality)
"""

from __future__ import annotations

import calendar
import json
import re
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
from src.paths import get_resource_root
from typing import Any

from src.engine.gst import (
    VALID_STATE_CODES,
    _is_safe_decimal,
    _q,
    validate_gstin,
)
from src.engine.launch_toolkit import (
    FORTY_LAKHS,
    STATES_10L_THRESHOLD,
    STATES_20L_THRESHOLD,
    TEN_LAKHS,
    TWENTY_LAKHS,
    _classify_msme_tier,
)
from src.ingest.shopify_csv import normalize_state_code
from src.schema import (
    AlertSeverity,
    BusinessActivityModel,
    ComplianceCalendarResult,
    ComplianceDeadlineItem,
    ComplianceOverviewResult,
    ComplianceProfileRequest,
    DeadlineCategory,
    DeadlineUrgency,
    EntityType,
    ExpenseCategory,
    GovtSchemeEvaluation,
    GovtSchemesResult,
    MAX_SAFE_MONEY,
    MSMETier,
    ReconciliationException,
    RegulatoryAlertItem,
    RegulatoryFeedResult,
    ReverseChargeKind,
    SafeEndState,
    SchemeEligibilityStatus,
    TriageBucket,
    WorkspaceComplianceSignals,
    WorkspaceStateResponse,
)
from src.schemas.tds import tds_form_name

ROOT = get_resource_root()
RULES_DATASET_PATH = ROOT / "datasets" / "compliance_rules_2026.json"
SCHEMES_DATASET_PATH = ROOT / "datasets" / "govt_schemes_d2c.json"

ZERO = Decimal("0.00")
ONE_CRORE = Decimal("10000000.00")
TWO_CRORE = Decimal("20000000.00")
FIVE_CRORE = Decimal("50000000.00")
FOUR_CRORE = Decimal("40000000.00")
HUNDRED_CRORE = Decimal("1000000000.00")

_FEATURE_SCREEN_ORDER: tuple[str, ...] = (
    "Money & Tax, Monthly Filing",
    "Money & Tax, Monthly Filing",
    "Money & Tax, More tools",
    "To-Do",
    "Money & Tax, Monthly Filing",
    "To-Do",
    "Money & Tax, More tools",
    "Setup, Connected Accounts",
    "Money & Tax, Monthly Filing",
    "Setup, My CA / CS",
    "Setup, Upload Files",
    "Money & Tax, Monthly Filing",
    "Setup, My CA / CS",
)


def _founder_screen_text(text: str) -> str:
    """Replace internal feature codes with the real founder-facing screen names."""

    def _replace(match: re.Match[str]) -> str:
        idx = int(match.group(0)[1:])
        if 1 <= idx <= len(_FEATURE_SCREEN_ORDER):
            return _FEATURE_SCREEN_ORDER[idx - 1]
        return "the right screen"

    return re.sub(
        r"\bSQLite\s+books\b", "books", re.sub(
            r"\bF(?:0[1-9]|1[0-3])\b", _replace, str(text or "")
        )
    )


def _modern_alert_text(text: str, on_date: date) -> str:
    """Apply new statutory form names and table labels to dataset alert wording."""
    out = _founder_screen_text(text)
    for legacy, code in (
        ("26Q", "26Q"),
        ("27Q", "27Q"),
        ("16A", "16A"),
        ("15CA", "15CA"),
        ("15CB", "15CB"),
        ("10F", "10F"),
    ):
        out = re.sub(
            rf"\bForm {legacy}\b",
            tds_form_name(code, on_date),
            out,
        )
    out = out.replace("Table 4(D)(1)", "Table 4(B)(1)")
    out = out.replace("Table 4(A)(3)", "Table 4(A)(2)")
    return out


def _fmt_inr(amount: Decimal) -> str:
    """Format Decimal as exact Indian comma-grouped Rupee string without floats."""
    q = _q(amount)
    sign = "-" if q < ZERO else ""
    abs_str = f"{abs(q):.2f}"
    int_part, frac_part = abs_str.split(".")
    if len(int_part) <= 3:
        grouped = int_part
    else:
        last3 = int_part[-3:]
        rest = int_part[:-3]
        chunks: list[str] = []
        while len(rest) > 2:
            chunks.append(rest[-2:])
            rest = rest[:-2]
        if rest:
            chunks.append(rest)
        grouped = ",".join(reversed(chunks)) + "," + last3
    return f"{sign}Rs {grouped}.{frac_part}"

# Exact CBIC Notification No. 76/2020-CT QRMP GSTR-3B due-date state groups
QRMP_GROUP_1_STATES = frozenset(
    {"CG", "MP", "GJ", "DN", "MH", "KA", "GA", "LD", "KL", "TN", "PY", "AN", "TS", "AP"}
)

KNOWN_PRODUCT_CATEGORIES = frozenset(
    {
        "apparel",
        "footwear",
        "skincare_cosmetics",
        "ayush_wellness",
        "packaged_food",
        "coffee_tea",
        "bags_leather",
        "jewellery",
        "home_decor",
        "electronics_gadgets",
        "brand_design_services",
        "pure_online_reseller",
    }
)

REDUCED_5PCT_EXPORT_CATEGORIES = frozenset(
    {"apparel", "footwear", "packaged_food", "coffee_tea"}
)

CORPORATE_OR_FIRM_ENTITIES = frozenset(
    {
        EntityType.PRIVATE_LIMITED,
        EntityType.LLP,
        EntityType.OPC,
        EntityType.PARTNERSHIP,
    }
)
DPIIT_ELIGIBLE_ENTITIES = frozenset(
    {EntityType.PRIVATE_LIMITED, EntityType.OPC, EntityType.LLP, EntityType.PARTNERSHIP}
)
DSC_MANDATORY_ENTITIES = frozenset(
    {EntityType.PRIVATE_LIMITED, EntityType.OPC, EntityType.LLP}
)


@lru_cache(maxsize=1)
def load_compliance_rules_dataset() -> dict[str, Any]:
    """Load curated 2025-2026 Indian D2C regulatory rules & sample presets."""
    raw = RULES_DATASET_PATH.read_text(encoding="utf-8")
    return json.loads(raw, parse_float=str, parse_int=str)


@lru_cache(maxsize=1)
def load_govt_schemes_dataset() -> dict[str, Any]:
    """Load curated honest Indian D2C government schemes catalog."""
    raw = SCHEMES_DATASET_PATH.read_text(encoding="utf-8")
    return json.loads(raw, parse_float=str, parse_int=str)


def load_sample_compliance_profile() -> dict[str, Any]:
    """Return default profile and named 1-click sample presets for the UI."""
    data = load_compliance_rules_dataset()
    presets = data.get("sample_presets", {})
    return {
        "default_profile": presets.get("d2c_growth_pvt_ltd", {}),
        "presets": presets,
    }


def extract_workspace_signals(ws: WorkspaceStateResponse) -> WorkspaceComplianceSignals:
    """Summarize live workspace books into exact Decimal signals without altering DB."""
    has_foreign_saas = False
    has_reverse_charge = False
    has_meta_india = False
    meta_total = ZERO
    has_sec_17_5 = False
    has_inv_or_pack = False
    verified_rcm_total = ZERO
    pending_rcm_igst = ZERO
    pending_rcm_total = ZERO

    all_bills = (*ws.verified_bills, *ws.pending_bills)
    for bill in all_bills:
        res = bill.result
        if (
            res.rcm_kind == ReverseChargeKind.IMPORT_OF_SERVICES
            or res.category == ExpenseCategory.FOREIGN_SAAS_RCM
            or (
                res.is_rcm
                and (res.currency or "").strip().upper() == "USD"
            )
        ):
            has_foreign_saas = True
        if res.is_rcm:
            has_reverse_charge = True
        if res.category == ExpenseCategory.META_ADS_SERVICE:
            has_meta_india = True
            meta_total += _q(res.total_amount)
        if res.category == ExpenseCategory.BLOCKED_SEC_17_5 or res.sec_17_5_blocked:
            has_sec_17_5 = True
        if res.category in {ExpenseCategory.INVENTORY_GOODS, ExpenseCategory.PACKAGING_GOODS}:
            has_inv_or_pack = True

    for v_bill in ws.verified_bills:
        v_res = v_bill.result
        if v_res.is_rcm:
            verified_rcm_total += (
                v_res.rcm_igst_payable
                + v_res.rcm_cgst_payable
                + v_res.rcm_sgst_payable
            )

    for p_bill in ws.pending_bills:
        p_res = p_bill.result
        if p_res.is_rcm:
            pending_rcm_igst += _q(p_res.rcm_igst_payable)
            pending_rcm_total += (
                p_res.rcm_igst_payable
                + p_res.rcm_cgst_payable
                + p_res.rcm_sgst_payable
            )

    at_risk_2b = (
        _q(ws.latest_gstr2b_recon.at_risk_itc_missing_or_mismatch)
        if ws.latest_gstr2b_recon is not None
        else ZERO
    )
    cod_pending = (
        _q(ws.latest_sales_recon.cod_pending_total)
        if ws.latest_sales_recon is not None
        else ZERO
    )

    return WorkspaceComplianceSignals(
        hydrated_from_workspace=bool(ws.seeded or all_bills),
        saved_bills_count=len(all_bills),
        pending_approval_count=ws.pending_approval_count,
        has_foreign_saas_bills=has_foreign_saas,
        verified_rcm_igst_payable=_q(ws.verified_rcm_igst_payable),
        pending_rcm_igst_payable=_q(pending_rcm_igst),
        has_reverse_charge_bills=has_reverse_charge,
        verified_reverse_charge_gst=_q(verified_rcm_total),
        pending_reverse_charge_gst=_q(pending_rcm_total),
        has_meta_india_bills=has_meta_india,
        meta_india_bill_total=_q(meta_total),
        has_sec_17_5_bills=has_sec_17_5,
        blocked_sec_17_5_itc=_q(ws.blocked_sec_17_5_itc),
        has_inventory_or_packaging_bills=has_inv_or_pack,
        at_risk_gstr2b_itc=at_risk_2b,
        cod_pending_total=cod_pending,
    )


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


def _validate_profile(
    req: ComplianceProfileRequest,
    *,
    source: str,
) -> tuple[str, str, list[ReconciliationException]]:
    """Fail closed on invalid state, GSTIN, negative money, >5Cr QRMP, or export > turnover."""
    exceptions: list[ReconciliationException] = []
    norm_state = normalize_state_code(req.brand_state)
    if norm_state not in VALID_STATE_CODES:
        _add_ex(
            exceptions,
            source=source,
            code="INVALID_BRAND_STATE",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=f"Brand state '{req.brand_state}' is not a valid Indian GST state code.",
            ref="brand_state",
        )

    cat = req.product_category.strip().lower()
    if cat not in KNOWN_PRODUCT_CATEGORIES:
        _add_ex(
            exceptions,
            source=source,
            code="INVALID_PRODUCT_CATEGORY",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=f"Unknown D2C product category '{req.product_category}'.",
            ref="product_category",
        )

    gstin_clean = req.brand_gstin.strip().upper()
    if gstin_clean:
        g_res = validate_gstin(gstin_clean)
        if not g_res.valid:
            _add_ex(
                exceptions,
                source=source,
                code="INVALID_BRAND_GSTIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Your own GST number {gstin_clean} is not right. {g_res.error}",
                ref=gstin_clean,
            )
        elif norm_state in VALID_STATE_CODES and g_res.state_code and g_res.state_code != norm_state:
            _add_ex(
                exceptions,
                source=source,
                code="GSTIN_STATE_MISMATCH",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    f"Brand GSTIN state prefix ({g_res.state_code}) does not match selected state ({norm_state})."
                ),
                ref=gstin_clean,
            )

    for field_name, amt in (
        ("prior_fy_turnover_inr", req.prior_fy_turnover_inr),
        ("aato_inr", req.aato_inr),
        ("plant_machinery_investment_inr", req.plant_machinery_investment_inr),
        ("export_turnover_inr", req.export_turnover_inr),
    ):
        if not _is_safe_decimal(amt, MAX_SAFE_MONEY) or amt < ZERO:
            _add_ex(
                exceptions,
                source=source,
                code="NEGATIVE_OR_UNSAFE_AMOUNT",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Field '{field_name}' must be a non-negative Rupee amount within safe limits.",
                ref=field_name,
            )

    if (
        _is_safe_decimal(req.aato_inr, MAX_SAFE_MONEY)
        and _is_safe_decimal(req.export_turnover_inr, MAX_SAFE_MONEY)
        and req.export_turnover_inr > req.aato_inr
    ):
        _add_ex(
            exceptions,
            source=source,
            code="EXPORT_TURNOVER_EXCEEDS_AATO",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=_q(req.export_turnover_inr - req.aato_inr),
            narration=(
                f"Export turnover (Rs {_q(req.export_turnover_inr)}) cannot exceed total current-year turnover "
                f"(Rs {_q(req.aato_inr)})."
            ),
            ref="export_turnover_inr",
        )

    if req.qrmp_opted and not req.gst_registered:
        _add_ex(
            exceptions,
            source=source,
            code="INVALID_QRMP_WITHOUT_GST",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration="QRMP quarterly GST filing requires an active GST registration.",
            ref="qrmp_opted",
        )

    if (
        req.qrmp_opted
        and _is_safe_decimal(req.prior_fy_turnover_inr, MAX_SAFE_MONEY)
        and req.prior_fy_turnover_inr > FIVE_CRORE
    ):
        _add_ex(
            exceptions,
            source=source,
            code="QRMP_INELIGIBLE_OVER_5CR",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=_q(req.prior_fy_turnover_inr - FIVE_CRORE),
            narration=(
                "QRMP quarterly GST filing is legally capped at prior-FY turnover <= Rs 5 Crore "
                "(CGST Rule 61A / Notification 84/2020-CT). Brands above Rs 5 Cr must file monthly."
            ),
            ref="qrmp_opted",
        )

    return norm_state, cat, exceptions


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    y, m_zero = divmod(total, 12)
    return y, m_zero + 1


def _safe_date(year: int, month: int, day: int) -> date:
    last_dom = calendar.monthrange(year, month)[1]
    return date(year, month, min(day, last_dom))


def _month_label(year: int, month: int) -> str:
    return f"{calendar.month_abbr[month]} {year}"


def _classify_urgency(days_remaining: int) -> DeadlineUrgency:
    if days_remaining <= 0:
        return DeadlineUrgency.DUE_TODAY
    if days_remaining <= 5:
        return DeadlineUrgency.URGENT
    if days_remaining <= 15:
        return DeadlineUrgency.UPCOMING_SOON
    return DeadlineUrgency.SCHEDULED


def _mandatory_gst_trigger_reasons(
    req: ComplianceProfileRequest,
    norm_state: str,
) -> list[str]:
    reasons: list[str] = []
    if req.ships_interstate:
        reasons.append("Inter-state shipping triggers mandatory GST under CGST Sec 24(i)")
    if req.sells_on_marketplace:
        reasons.append("Marketplace selling triggers mandatory GST under CGST Sec 24(ix)")
    if req.uses_foreign_saas_usd or (
        req.workspace_signals is not None and req.workspace_signals.has_foreign_saas_bills
    ):
        reasons.append("Foreign SaaS USD Reverse Charge triggers mandatory GST under CGST Sec 24(iii)")

    if norm_state in STATES_10L_THRESHOLD:
        limit = TEN_LAKHS
    elif norm_state in STATES_20L_THRESHOLD:
        limit = TWENTY_LAKHS
    else:
        is_services = (
            req.activity_model == BusinessActivityModel.SERVICES_ONLY
            or req.product_category.strip().lower() == "brand_design_services"
        )
        limit = TWENTY_LAKHS if is_services else FORTY_LAKHS

    max_turn = max(_q(req.prior_fy_turnover_inr), _q(req.aato_inr))
    if max_turn > limit:
        reasons.append(
            f"Aggregate turnover (Rs {max_turn}) exceeds {norm_state} threshold (Rs {limit}) under Sec 22"
        )
    return reasons


def build_compliance_calendar(req: ComplianceProfileRequest) -> ComplianceCalendarResult:
    """Compute upcoming statutory deadlines tailored to brand entity, state, QRMP, exports, and TDS."""
    norm_state, _, exceptions = _validate_profile(req, source="compliance_calendar")
    if exceptions:
        return ComplianceCalendarResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            entity_type=req.entity_type,
            brand_state=norm_state,
            qrmp_opted=req.qrmp_opted,
            as_of_date=req.as_of_date,
            horizon_days=req.horizon_days,
            exceptions=tuple(exceptions),
            plain_english_summary=f"Blocked: {exceptions[0].narration}",
        )

    as_of = req.as_of_date
    end_date = as_of + timedelta(days=req.horizon_days)
    signals = req.workspace_signals
    has_exports = req.exports_goods or req.export_turnover_inr > ZERO
    has_meta_or_tds_activity = req.runs_meta_india_ads or (
        signals is not None and signals.has_meta_india_bills
    )
    tds_applicable = (
        req.entity_type != EntityType.PROPRIETORSHIP
        or _q(req.prior_fy_turnover_inr) > ONE_CRORE
    )
    auth_note = (
        "Sign with Director/Partner Class 3 DSC (Rule 26(1); EVC OTP only if Nil Return under Rule 67A)."
        if req.entity_type in DSC_MANDATORY_ENTITIES
        else "Can sign with Aadhaar/SMS EVC OTP or Class 3 DSC (Rule 26(1))."
    )
    qrmp_group_label = (
        "Group 1 (22nd due date)"
        if (req.qrmp_opted and norm_state in QRMP_GROUP_1_STATES)
        else ("Group 2 (24th due date)" if req.qrmp_opted else "")
    )

    items: dict[str, ComplianceDeadlineItem] = {}
    warnings: list[str] = []

    def add_deadline(
        *,
        deadline_id: str,
        category: DeadlineCategory,
        form_code: str,
        title: str,
        due_dt: date,
        mandatory: bool,
        law_ref: str,
        penalty_note: str,
        auth_txt: str,
        action: str,
        return_period: str = "",
    ) -> None:
        if not (as_of <= due_dt <= end_date):
            return
        if deadline_id in items:
            return
        rem = (due_dt - as_of).days
        items[deadline_id] = ComplianceDeadlineItem(
            deadline_id=deadline_id,
            category=category,
            form_code=form_code,
            title=title,
            due_date=due_dt,
            days_remaining=rem,
            urgency=_classify_urgency(rem),
            mandatory=mandatory,
            law_reference=law_ref,
            penalty_or_interest_note=penalty_note,
            auth_note=auth_txt,
            plain_english_action=action,
            return_period=return_period,
        )

    # 1. Monthly / Quarterly GST & Monthly TDS Deposits
    months_span = (end_date.year - as_of.year) * 12 + (end_date.month - as_of.month) + 2
    for delta in range(-2, months_span + 1):
        tax_y, tax_m = _shift_month(as_of.year, as_of.month, delta)
        if (tax_y, tax_m) < (2017, 7):
            continue
        due_y, due_m = _shift_month(tax_y, tax_m, 1)
        tax_lbl = _month_label(tax_y, tax_m)
        period_key = f"{tax_m:02d}{tax_y}"

        if req.gst_registered:
            if not req.qrmp_opted:
                add_deadline(
                    deadline_id=f"GST-GSTR1-{period_key}",
                    return_period=period_key,
                    category=DeadlineCategory.GST,
                    form_code="GSTR-1",
                    title=f"File your sales return, GSTR-1 ({tax_lbl})",
                    due_dt=_safe_date(due_y, due_m, 11),
                    mandatory=True,
                    law_ref="CGST Sec 37 & Rule 59 (Table 12A/12B HSN Split)",
                    penalty_note="Rs 50/day late fee (Rs 20/day for Nil) + locks GSTR-3B Table 3.1.",
                    auth_txt=auth_note,
                    action=f"Verify all {tax_lbl} Shopify, B2B & RTO credit notes in Money & Tax, Monthly Filing before filing.",
                )
                add_deadline(
                    deadline_id=f"GST-IMS-{period_key}",
                    return_period=period_key,
                    category=DeadlineCategory.GST,
                    form_code="IMS CUT-OFF",
                    title=f"Check your supplier bills ({tax_lbl})",
                    due_dt=_safe_date(due_y, due_m, 14),
                    mandatory=True,
                    law_ref="GSTN IMS 14th Generation Window",
                    penalty_note="Unrecognized bills left as 'No Action' auto-accept on the 14th into GSTR-2B.",
                    auth_txt="",
                    action="Reject unknown vendor bills & freeze mismatched bills before 14th in Money & Tax, Monthly Filing.",
                )
                add_deadline(
                    deadline_id=f"GST-GSTR3B-{period_key}",
                    return_period=period_key,
                    category=DeadlineCategory.GST,
                    form_code="GSTR-3B",
                    title=f"Pay your GST and file GSTR-3B ({tax_lbl})",
                    due_dt=_safe_date(due_y, due_m, 20),
                    mandatory=True,
                    law_ref="CGST Sec 39, Rule 88A & Sec 49(4) Cash RCM",
                    penalty_note="Rs 50/day late fee + 18% p.a. interest on delayed cash tax + Rule 88C/88D blocks.",
                    auth_txt=auth_note,
                    action=f"Pay Foreign SaaS RCM 100% in Cash & file {tax_lbl} GSTR-3B (use GSTR-1A first if sales missed).",
                )
            else:
                if tax_m in {3, 6, 9, 12}:
                    q_end_lbl = _month_label(tax_y, tax_m)
                    g3b_day = 22 if norm_state in QRMP_GROUP_1_STATES else 24
                    add_deadline(
                        deadline_id=f"GST-QRMP-GSTR1-{period_key}",
                        return_period=period_key,
                        category=DeadlineCategory.GST,
                        form_code="GSTR-1 (QRMP)",
                        title=f"File your sales return, GSTR-1 (quarter up to {q_end_lbl})",
                        due_dt=_safe_date(due_y, due_m, 13),
                        mandatory=True,
                        law_ref="CGST Rule 59(2) & Rule 61A (QRMP Quarterly)",
                        penalty_note="Rs 50/day late fee + blocks Table 3.1 auto-population.",
                        auth_txt=auth_note,
                        action=f"Reconcile remaining B2C/B2B quarter sales ending {q_end_lbl} cleanly.",
                    )
                    add_deadline(
                        deadline_id=f"GST-IMS-{period_key}",
                        return_period=period_key,
                        category=DeadlineCategory.GST,
                        form_code="IMS CUT-OFF",
                        title=f"Check your supplier bills (quarter up to {q_end_lbl})",
                        due_dt=_safe_date(due_y, due_m, 14),
                        mandatory=True,
                        law_ref="GSTN IMS QRMP Cut-off",
                        penalty_note="Unknown supplier bills left on No Action auto-accept into quarterly GSTR-2B.",
                        auth_txt="",
                        action="Clear IMS Pending/No-Action bills in Money & Tax, Monthly Filing before 14th.",
                    )
                    add_deadline(
                        deadline_id=f"GST-QRMP-GSTR3B-{period_key}",
                        return_period=period_key,
                        category=DeadlineCategory.GST,
                        form_code="GSTR-3B (QRMP)",
                        title=f"Pay your GST and file GSTR-3B (quarter up to {q_end_lbl})",
                        due_dt=_safe_date(due_y, due_m, g3b_day),
                        mandatory=True,
                        law_ref="Notification 76/2020-CT (State Group Due Date)",
                        penalty_note="Rs 50/day late fee + 18% p.a. interest after balance PMT-06 adjustment.",
                        auth_txt=auth_note,
                        action=f"File {norm_state} QRMP GSTR-3B by the {g3b_day}th using Rule 88A IGST-first credit offset.",
                    )
                else:
                    add_deadline(
                        deadline_id=f"GST-IFF-{period_key}",
                        return_period=period_key,
                        category=DeadlineCategory.GST,
                        form_code="IFF (QRMP)",
                        title=f"Optional: report sales to businesses ({tax_lbl})",
                        due_dt=_safe_date(due_y, due_m, 13),
                        mandatory=False,
                        law_ref="CGST Rule 59(2) (QRMP Month 1/2 Optional IFF)",
                        penalty_note="No late fee if skipped, but B2B buyers wait for their monthly credit until quarter-end.",
                        auth_txt=auth_note,
                        action=f"Upload {tax_lbl} B2B wholesale invoices (up to Rs 50L) if business buyers need ITC monthly.",
                    )
                    add_deadline(
                        deadline_id=f"GST-IMS-{period_key}",
                        return_period=period_key,
                        category=DeadlineCategory.GST,
                        form_code="IMS CUT-OFF",
                        title=f"Check your supplier bills ({tax_lbl})",
                        due_dt=_safe_date(due_y, due_m, 14),
                        mandatory=True,
                        law_ref="GSTN IMS Framework",
                        penalty_note="Avoid unknown bills sitting on No Action.",
                        auth_txt="",
                        action=f"Check new {tax_lbl} supplier bills in the Money & Tax, Monthly Filing IMS inbox.",
                    )
                    add_deadline(
                        deadline_id=f"GST-PMT06-{period_key}",
                        return_period=period_key,
                        category=DeadlineCategory.GST,
                        form_code="PMT-06 (QRMP)",
                        title=f"Pay your GST ({tax_lbl})",
                        due_dt=_safe_date(due_y, due_m, 25),
                        mandatory=True,
                        law_ref="CGST Rule 61(3) (Fixed Sum 35% or Self-Assessment Method)",
                        penalty_note="18% p.a. interest if self-assessment underpays quarterly liability.",
                        auth_txt="",
                        action=f"Deposit {tax_lbl} monthly tax estimate via PMT-06 before the 25th.",
                    )

        if tds_applicable and has_meta_or_tds_activity:
            # Income Tax Rule 30: March TDS is due April 30; all other months due 7th of next month.
            if tax_m == 3:
                tds_due = _safe_date(tax_y, 4, 30)
            else:
                tds_due = _safe_date(due_y, due_m, 7)
            if (tax_y, tax_m) >= (2026, 4):
                rule_ref = "Income-tax Act 2025, Section 393 (earlier Section 194C)"
            elif tax_m == 3:
                rule_ref = "Income Tax Rule 30(2)(b) (Special March Due Date: Apr 30)"
            else:
                rule_ref = "Income Tax Sec 194C & Rule 30(2)(b) (7th of Next Month)"
            add_deadline(
                deadline_id=f"TDS-CHALLAN-{period_key}",
                category=DeadlineCategory.TDS,
                form_code="ITNS 281 (TDS)",
                title=f"Pay the TDS you held back ({tax_lbl})",
                due_dt=tds_due,
                mandatory=True,
                law_ref=rule_ref,
                penalty_note="1.5% per month interest for late deposit + 30% expense disallowance under Sec 40(a)(ia).",
                auth_txt="",
                action=f"Deposit 2% TDS deducted on {tax_lbl} Meta India / agency bills via Challan 281.",
            )

    # 2. Quarterly & Annual Statutory Filings across spanned Financial Years
    prior_fy_start = as_of.year - 1 if as_of.month >= 4 else as_of.year - 2
    for fy_start in range(as_of.year - 2, end_date.year + 2):
        fy_label = f"FY {fy_start}-{str(fy_start + 1)[-2:]}"
        fy_turnover = (
            _q(req.prior_fy_turnover_inr)
            if fy_start <= prior_fy_start
            else _q(req.aato_inr)
        )

        # Export LUT RFD-11 annual renewal (due March 31 for upcoming FY starting Apr 1)
        if req.gst_registered and has_exports:
            next_fy_lbl = f"FY {fy_start + 1}-{str(fy_start + 2)[-2:]}"
            add_deadline(
                deadline_id=f"EXP-LUT-{fy_start + 1}",
                category=DeadlineCategory.EXPORT,
                form_code="GST RFD-11 (LUT)",
                title=f"Renew your export letter, LUT ({next_fy_lbl})",
                due_dt=date(fy_start + 1, 3, 31),
                mandatory=True,
                law_ref="CGST Rule 96A & Circular 37/11/2018-GST",
                penalty_note="Shipping exports without active LUT forces upfront 5%-18% IGST payment.",
                auth_txt="Apply online at gst.gov.in (₹0 govt fee, instant ARN).",
                action=f"Renew Form GST RFD-11 before 31 Mar {fy_start + 1} so exports stay tax-free.",
            )

        # GST Annual Returns (GSTR-9 > 2 Cr, GSTR-9C > 5 Cr) matched to each FY's turnover
        if req.gst_registered and fy_turnover > TWO_CRORE:
            add_deadline(
                deadline_id=f"GST-GSTR9-{fy_start}",
                category=DeadlineCategory.GST,
                form_code="GSTR-9",
                title=f"File the yearly GST return, GSTR-9 ({fy_label})",
                due_dt=date(fy_start + 1, 12, 31),
                mandatory=True,
                law_ref="CGST Sec 44 (Mandatory Above Rs 2 Cr Turnover)",
                penalty_note="Rs 50-Rs 200/day tiered late fee capped up to 0.04%-0.50% of state turnover.",
                auth_txt=auth_note,
                action=f"Hand the Tally/GSTR-3B pack from Money & Tax, Monthly Filing to your CA to file {fy_label} GSTR-9.",
            )
            if fy_turnover > FIVE_CRORE:
                add_deadline(
                    deadline_id=f"GST-GSTR9C-{fy_start}",
                    category=DeadlineCategory.GST,
                    form_code="GSTR-9C",
                    title=f"File the yearly GST check, GSTR-9C ({fy_label})",
                    due_dt=date(fy_start + 1, 12, 31),
                    mandatory=True,
                    law_ref="CGST Sec 44 & Rule 80(3) (Above Rs 5 Cr Turnover)",
                    penalty_note="Applies whenever aggregate turnover exceeds Rs 5 Crore.",
                    auth_txt=auth_note,
                    action=f"File self-certified GSTR-9C reconciliation alongside GSTR-9 for {fy_label}.",
                )

        # Quarterly TDS Form 140/131 (Meta Ads Cash Recovery)
        if tds_applicable and has_meta_or_tds_activity:
            q_rows = (
                ("Q1 (Apr-Jun)", date(fy_start, 7, 31), date(fy_start, 8, 15)),
                ("Q2 (Jul-Sep)", date(fy_start, 10, 31), date(fy_start, 11, 15)),
                ("Q3 (Oct-Dec)", date(fy_start + 1, 1, 31), date(fy_start + 1, 2, 15)),
                ("Q4 (Jan-Mar)", date(fy_start + 1, 5, 31), date(fy_start + 1, 6, 15)),
            )
            use_new_tds_forms = fy_start >= 2026
            form_26q_label = tds_form_name("26Q", date(fy_start, 4, 1))
            form_16a_label = tds_form_name("16A", date(fy_start, 4, 1))
            for q_name, q26_dt, f16a_dt in q_rows:
                if use_new_tds_forms:
                    add_deadline(
                        deadline_id=f"TDS-26Q-{fy_start}-{q_name[:2]}",
                        category=DeadlineCategory.TDS,
                        form_code="Form 140",
                        title=f"File your TDS statement, {form_26q_label}: {q_name} ({fy_label})",
                        due_dt=q26_dt,
                        mandatory=True,
                        law_ref=(
                            "Income-tax Act 2025, Section 397 (earlier Section 200(3))"
                        ),
                        penalty_note=(
                            "Rs 200 a day late fee, plus a penalty of Rs 10,000 to Rs 1,00,000."
                        ),
                        auth_txt="",
                        action=(
                            f"File {q_name} {form_26q_label} on TRACES so Meta India receives "
                            "credit for deducted TDS."
                        ),
                    )
                    add_deadline(
                        deadline_id=f"TDS-16A-{fy_start}-{q_name[:2]}",
                        category=DeadlineCategory.TDS,
                        form_code="Form 131",
                        title=f"Send Meta its TDS certificate, {form_16a_label}: {q_name} ({fy_label})",
                        due_dt=f16a_dt,
                        mandatory=True,
                        law_ref="Income-tax Rules 2026 (15 days after Form 140)",
                        penalty_note=(
                            "Rs 200 a day late fee, plus a penalty of Rs 10,000 to Rs 1,00,000."
                        ),
                        auth_txt="",
                        action=(
                            f"Download {q_name} {form_16a_label} from TRACES & upload in "
                            "Meta Business Billing."
                        ),
                    )
                else:
                    add_deadline(
                        deadline_id=f"TDS-26Q-{fy_start}-{q_name[:2]}",
                        category=DeadlineCategory.TDS,
                        form_code="Form 26Q",
                        title=f"File your TDS statement, Form 26Q: {q_name} ({fy_label})",
                        due_dt=q26_dt,
                        mandatory=True,
                        law_ref="Income Tax Sec 200(3) & Rule 31A",
                        penalty_note="Sec 234E mandatory Rs 200/day late fee + Sec 271H penalty (Rs 10k-Rs 1L).",
                        auth_txt="",
                        action=f"File {q_name} 26Q on TRACES so Meta India receives credit for deducted TDS.",
                    )
                    add_deadline(
                        deadline_id=f"TDS-16A-{fy_start}-{q_name[:2]}",
                        category=DeadlineCategory.TDS,
                        form_code="Form 16A",
                        title=f"Send Meta its TDS certificate, Form 16A: {q_name} ({fy_label})",
                        due_dt=f16a_dt,
                        mandatory=True,
                        law_ref="Income Tax Rule 31 (15 Days After Form 26Q)",
                        penalty_note="Meta India only refunds/credits your 2% TDS after you upload TRACES Form 16A.",
                        auth_txt="",
                        action=f"Download {q_name} Form 16A from TRACES & upload in Meta Business Billing.",
                    )

        # Income Tax Advance Tax & ITR (emit ITR whenever that FY had > Rs 0 turnover or corporate entity)
        if _q(req.aato_inr) > ZERO:
            adv_rows = (
                ("15% of the year's tax", date(fy_start, 6, 15)),
                ("45% of the year's tax", date(fy_start, 9, 15)),
                ("75% of the year's tax", date(fy_start, 12, 15)),
                ("100% of the year's tax", date(fy_start + 1, 3, 15)),
            )
            for inst_lbl, adv_dt in adv_rows:
                add_deadline(
                    deadline_id=f"IT-ADV-{fy_start}-{adv_dt.strftime('%m%d')}",
                    category=DeadlineCategory.INCOME_TAX,
                    form_code="ADVANCE TAX",
                    title=f"Advance income tax: {inst_lbl} ({fy_label})",
                    due_dt=adv_dt,
                    mandatory=True,
                    law_ref="Income Tax Sec 208 & Sec 211 (If Net Tax >= Rs 10,000)",
                    penalty_note="1% per month interest under Sec 234B & Sec 234C if skipped.",
                    auth_txt="",
                    action=f"Estimate YTD profit for {fy_label} and pay Advance Tax if annual tax >= Rs 10,000.",
                )

        if fy_turnover > ZERO or req.entity_type in {EntityType.PRIVATE_LIMITED, EntityType.OPC, EntityType.LLP}:
            is_audit_or_company = (
                req.entity_type in {EntityType.PRIVATE_LIMITED, EntityType.OPC}
                or fy_turnover > ONE_CRORE
            )
            itr_due = date(fy_start + 1, 10, 31) if is_audit_or_company else date(fy_start + 1, 7, 31)
            itr_ref = (
                "Income Tax Sec 139(1) (Audit / Company Due Date Oct 31)"
                if is_audit_or_company
                else "Income Tax Sec 139(1) (Non-Audit Individual / Firm / LLP Due Date Jul 31)"
            )
            add_deadline(
                deadline_id=f"IT-ITR-{fy_start}",
                category=DeadlineCategory.INCOME_TAX,
                form_code="ITR Filing",
                title=f"Yearly income tax return ({fy_label})",
                due_dt=itr_due,
                mandatory=True,
                law_ref=itr_ref,
                penalty_note="Sec 234F Rs 1,000-Rs 5,000 late fee + loss of carry-forward losses.",
                auth_txt="",
                action=f"Export Tally/Zoho books from Money & Tax, Monthly Filing for your CA to finalize {fy_label} ITR.",
            )

        # Entity-Aware ROC / MCA Deadlines
        has_msme_vendors = req.buys_from_micro_small_vendors or (
            signals is not None and signals.has_inventory_or_packaging_bills
        )
        if req.entity_type in {EntityType.PRIVATE_LIMITED, EntityType.OPC}:
            if has_msme_vendors:
                add_deadline(
                    deadline_id=f"ROC-MSME1-H1-{fy_start}",
                    category=DeadlineCategory.ROC_MCA,
                    form_code="Form MSME-1",
                    title=f"Report small suppliers paid after 45 days, MSME-1 (Apr-Sep {fy_start})",
                    due_dt=date(fy_start, 10, 31),
                    mandatory=True,
                    law_ref="MCA MSME Order & Companies Act Sec 405",
                    penalty_note="Applicable whenever Micro/Small supplier bills remain unpaid >45 days; heavy Sec 405 penalties.",
                    auth_txt="Company CS / Director DSC on MCA V3 portal.",
                    action="Check Udyam vendor aging; file NIL or overdue report if any Micro/Small bill >45 days.",
                )
                add_deadline(
                    deadline_id=f"ROC-MSME1-H2-{fy_start}",
                    category=DeadlineCategory.ROC_MCA,
                    form_code="Form MSME-1",
                    title=f"Report small suppliers paid after 45 days, MSME-1 (Oct {fy_start}-Mar {fy_start + 1})",
                    due_dt=date(fy_start + 1, 4, 30),
                    mandatory=True,
                    law_ref="MCA MSME Order & Companies Act Sec 405",
                    penalty_note="File only if Micro/Small vendor dues exceeded 45 days.",
                    auth_txt="Company CS / Director DSC on MCA V3 portal.",
                    action="Clear Micro/Small vendor bills before Mar 31 (Sec 43B(h)) and report any >45d dues.",
                )

            add_deadline(
                deadline_id=f"ROC-DPT3-{fy_start}",
                category=DeadlineCategory.ROC_MCA,
                form_code="Form DPT-3",
                title=f"Yearly report of loans and deposits, DPT-3 ({fy_label})",
                due_dt=date(fy_start + 1, 6, 30),
                mandatory=True,
                law_ref="Companies (Acceptance of Deposits) Rules Rule 16",
                penalty_note="Mandatory for Pvt Ltd & OPC with any outstanding loans/advances on Mar 31.",
                auth_txt="Practicing CA/CS certification + Director DSC.",
                action="Confirm founder loans/COD advances as of Mar 31 for DPT-3.",
            )
            add_deadline(
                deadline_id=f"ROC-DIR3KYC-{fy_start}",
                category=DeadlineCategory.ROC_MCA,
                form_code="DIR-3 KYC",
                title=f"Director KYC check, DIR-3 ({fy_label})",
                due_dt=date(fy_start + 1, 9, 30),
                mandatory=True,
                law_ref="Companies (Appointment & Qualification of Directors) G.S.R. 943(E)",
                penalty_note="Rs 5,000 flat MCA penalty if DIN is deactivated (check triennial cycle & 30-day address/mobile change rule).",
                auth_txt="Director PAN + Aadhaar + Mobile/Email OTP.",
                action="Verify every Director's DIN status (triennial DIR-3 KYC-WEB or within 30 days of phone/address change).",
            )
            if req.entity_type == EntityType.OPC:
                aoc4_due = date(fy_start + 1, 3, 31) + timedelta(days=180)
                aoc4_ref = "Companies Act Sec 137(1) 3rd Proviso (OPC 180 Days From FY Close = Sep 27)"
            else:
                aoc4_due = date(fy_start + 1, 10, 30)
                aoc4_ref = "Companies Act Sec 137(1) (30 Days From Sep 30 AGM = Oct 30)"
            add_deadline(
                deadline_id=f"ROC-AOC4-{fy_start}",
                category=DeadlineCategory.ROC_MCA,
                form_code="Form AOC-4",
                title=f"File the yearly accounts, AOC-4 ({fy_label})",
                due_dt=aoc4_due,
                mandatory=True,
                law_ref=aoc4_ref,
                penalty_note="Rs 100/day uncapped additional MCA late fee (no ceiling!).",
                auth_txt="Statutory Auditor + Director DSC.",
                action="Send finalized books from Money & Tax, Monthly Filing to your Statutory Auditor for AOC-4 filing (Rs 100/day penalty if missed).",
            )
            add_deadline(
                deadline_id=f"ROC-MGT7A-{fy_start}",
                category=DeadlineCategory.ROC_MCA,
                form_code="Form MGT-7A",
                title=f"File the company's yearly return, MGT-7A ({fy_label})",
                due_dt=date(fy_start + 1, 11, 29),
                mandatory=True,
                law_ref="Companies Act Sec 92 (60 Days From AGM)",
                penalty_note="Rs 100/day uncapped MCA additional fee.",
                auth_txt="Director DSC (small company/OPC).",
                action="Share updated shareholding & director list with your CS/CA for MGT-7A.",
            )
        elif req.entity_type == EntityType.LLP:
            add_deadline(
                deadline_id=f"ROC-LLP11-{fy_start}",
                category=DeadlineCategory.ROC_MCA,
                form_code="LLP Form 11",
                title=f"File the LLP's yearly return, Form 11 ({fy_label})",
                due_dt=date(fy_start + 1, 5, 30),
                mandatory=True,
                law_ref="LLP Act Sec 35 (60 Days From FY End = May 30)",
                penalty_note="Rs 100/day uncapped MCA late fee per day.",
                auth_txt="Designated Partner Class 3 DSC.",
                action="Confirm partner contribution details for LLP Form 11 before May 30.",
            )
            add_deadline(
                deadline_id=f"ROC-DIR3KYC-{fy_start}",
                category=DeadlineCategory.ROC_MCA,
                form_code="DIR-3 KYC",
                title=f"Partner KYC check, DIR-3 ({fy_label})",
                due_dt=date(fy_start + 1, 9, 30),
                mandatory=True,
                law_ref="Companies/LLP G.S.R. 943(E) KYC Rule",
                penalty_note="Rs 5,000 flat penalty if DPIN deactivates.",
                auth_txt="Designated Partner OTP/DSC.",
                action="Verify every Designated Partner's DPIN status before Sep 30.",
            )
            add_deadline(
                deadline_id=f"ROC-LLP8-{fy_start}",
                category=DeadlineCategory.ROC_MCA,
                form_code="LLP Form 8",
                title=f"File the LLP's yearly accounts, Form 8 ({fy_label})",
                due_dt=date(fy_start + 1, 10, 30),
                mandatory=True,
                law_ref="LLP Rule 24 (Audit Exempt If Turnover <= Rs 40L & Contribution <= Rs 25L)",
                penalty_note="Rs 100/day uncapped MCA late fee.",
                auth_txt="Two Designated Partners + CA/CS certification.",
                action="Prepare balance sheet & P&L from the books in Money & Tax, Monthly Filing for LLP Form 8 before Oct 30.",
            )

    sorted_deadlines = tuple(
        sorted(
            items.values(),
            key=lambda d: (d.due_date, d.category.value, d.form_code),
        )
    )
    urgent_count = sum(
        1
        for d in sorted_deadlines
        if d.urgency in {DeadlineUrgency.DUE_TODAY, DeadlineUrgency.URGENT}
    )

    if not req.gst_registered:
        triggers = _mandatory_gst_trigger_reasons(req, norm_state)
        if triggers:
            _add_ex(
                exceptions,
                source="compliance_calendar",
                code="GST_REGISTRATION_MANDATORY",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=ZERO,
                narration=f"GST filings omitted because gst_registered=False, but {triggers[0]}.",
                ref="gst_registered",
            )
            warnings.append(triggers[0])

    if req.gst_registered and has_exports and not req.has_export_lut_active:
        warnings.append(
            "You export D2C orders without an active Export LUT (Form GST RFD-11) — apply before dispatching."
        )

    if signals is not None and signals.hydrated_from_workspace and signals.pending_approval_count > 0:
        warnings.append(
            f"Saved books in To-Do still have {signals.pending_approval_count} bill(s) awaiting your approval before filing."
        )

    next_dl = sorted_deadlines[0] if sorted_deadlines else None
    has_review = urgent_count > 0 or bool(exceptions) or bool(warnings)
    safe_state = SafeEndState.NEEDS_REVIEW if has_review else SafeEndState.AUTO_VERIFIED

    if next_dl is not None:
        summary = (
            f"Found {len(sorted_deadlines)} upcoming deadline(s) in the next {req.horizon_days} days "
            f"({urgent_count} urgent <=5 days). Next due: {next_dl.form_code} on {next_dl.due_date.isoformat()}."
        )
    else:
        summary = f"No statutory deadlines fall between {as_of.isoformat()} and {end_date.isoformat()}."

    return ComplianceCalendarResult(
        safe_end_state=safe_state,
        brand_name=req.brand_name.strip(),
        entity_type=req.entity_type,
        brand_state=norm_state,
        qrmp_opted=req.qrmp_opted,
        qrmp_state_group=qrmp_group_label,
        as_of_date=as_of,
        horizon_days=req.horizon_days,
        total_deadlines=len(sorted_deadlines),
        urgent_count=urgent_count,
        next_deadline=next_dl,
        deadlines=sorted_deadlines,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )


def evaluate_regulatory_alerts(req: ComplianceProfileRequest) -> RegulatoryFeedResult:
    """Emit zero-spam Indian 2025-2026 regulatory alerts tailored strictly to brand profile & books."""
    norm_state, cat, exceptions = _validate_profile(req, source="regulatory_feed")
    if exceptions:
        return RegulatoryFeedResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            exceptions=tuple(exceptions),
            plain_english_summary=f"Blocked: {exceptions[0].narration}",
        )

    dataset = load_compliance_rules_dataset()
    rules_by_id = {str(r["rule_id"]): r for r in dataset.get("rules", [])}
    signals = req.workspace_signals
    hydrated = bool(signals is not None and signals.hydrated_from_workspace)
    max_turn = max(_q(req.prior_fy_turnover_inr), _q(req.aato_inr))
    has_exports = req.exports_goods or _q(req.export_turnover_inr) > ZERO
    alerts: list[RegulatoryAlertItem] = []

    def add_alert(
        rule_id: str,
        *,
        triggered_by: str,
        book_amount: Decimal | None = None,
        severity_override: AlertSeverity | None = None,
    ) -> None:
        meta = rules_by_id[rule_id]
        sev = severity_override or AlertSeverity(str(meta["severity"]))
        on_date = req.as_of_date
        alerts.append(
            RegulatoryAlertItem(
                rule_id=rule_id,
                title=_modern_alert_text(str(meta["title"]), on_date),
                severity=sev,
                category=DeadlineCategory(str(meta["category"])),
                law_reference=_modern_alert_text(str(meta["law_reference"]), on_date),
                effective_date=str(meta["effective_date"]),
                triggered_by=_founder_screen_text(triggered_by),
                book_amount_inr=_q(book_amount) if book_amount is not None else None,
                plain_english_summary=_modern_alert_text(
                    str(meta["plain_english_summary"]), on_date
                ),
                action_required=_modern_alert_text(
                    str(meta["action_required"]), on_date
                ),
            )
        )

    # 1. Mandatory GST registration trigger check
    if not req.gst_registered:
        triggers = _mandatory_gst_trigger_reasons(req, norm_state)
        if triggers:
            add_alert("REG_GST_REGISTRATION_MANDATORY", triggered_by="; ".join(triggers))

    # 2. GST 2.0 Coupon Cliff (apparel / footwear)
    if cat in {"apparel", "footwear"}:
        add_alert(
            "REG_GST2_COUPON_CLIFF",
            triggered_by=f"Product category is '{cat}' (subject to Rs 2,500 GST 2.0 rate cliff).",
        )

    # 3. GST 2.0 daily essentials / strict 6-digit split
    if cat in {"skincare_cosmetics", "packaged_food", "coffee_tea", "home_decor"} or (
        signals is not None and signals.has_inventory_or_packaging_bills
    ):
        add_alert(
            "REG_GST2_DAILY_ESSENTIALS_CUT",
            triggered_by=(
                "Cartons/packaging bills saved in books + skincare/food 5% vs 18% HSN split."
                if (signals is not None and signals.has_inventory_or_packaging_bills)
                else f"Category '{cat}' has split 5% vs 18% 6-digit GST 2.0 HSN slabs."
            ),
        )

    # 4. E-Invoicing > 5 Cr (or nearing 5 Cr between 4 Cr and 5 Cr)
    if req.gst_registered and max_turn > FIVE_CRORE:
        add_alert(
            "REG_EINVOICE_5CR_MANDATE",
            triggered_by=f"Annual turnover Rs {max_turn} exceeds the Rs 5 Crore E-Invoicing threshold.",
            book_amount=max_turn,
            severity_override=AlertSeverity.CRITICAL,
        )
    elif req.gst_registered and max_turn >= FOUR_CRORE:
        add_alert(
            "REG_EINVOICE_5CR_MANDATE",
            triggered_by=f"Turnover Rs {max_turn} is nearing the Rs 5 Crore E-Invoicing threshold.",
            book_amount=max_turn,
            severity_override=AlertSeverity.MEDIUM,
        )

    # 5. Reverse charge GST paid in cash (any RCM bill, not only foreign software)
    has_any_rcm = bool(
        signals is not None
        and (signals.has_reverse_charge_bills or signals.has_foreign_saas_bills)
    )
    if req.uses_foreign_saas_usd or has_any_rcm:
        rcm_amt: Decimal | None = None
        if signals is not None and signals.verified_reverse_charge_gst > ZERO:
            rcm_amt = _q(signals.verified_reverse_charge_gst)
            trig = (
                f"Your saved bills have {_fmt_inr(rcm_amt)} GST that you pay yourself "
                "(reverse charge)."
            )
        elif signals is not None and signals.pending_reverse_charge_gst > ZERO:
            rcm_amt = _q(signals.pending_reverse_charge_gst)
            trig = (
                f"Your saved bills have {_fmt_inr(rcm_amt)} GST that you pay yourself "
                "(reverse charge), waiting for your approval in To-Do."
            )
        else:
            trig = "Brand uses Foreign SaaS USD tools (Shopify / OpenAI / Klaviyo)."
        add_alert("REG_FOREIGN_SAAS_RCM_CASH", triggered_by=trig, book_amount=rcm_amt)

    # 6. Meta India 194C TDS
    if req.runs_meta_india_ads or (signals is not None and signals.has_meta_india_bills):
        tds_applies = (
            req.entity_type != EntityType.PROPRIETORSHIP
            or _q(req.prior_fy_turnover_inr) > ONE_CRORE
        )
        meta_amt = signals.meta_india_bill_total if (hydrated and signals is not None and signals.meta_india_bill_total > ZERO) else None
        if tds_applies:
            trig = (
                f"Saved books contain Rs {meta_amt} Meta India ad bills requiring 2% Sec 194C TDS."
                if meta_amt is not None
                else f"Brand ({req.entity_type.value}) runs Meta India ads subject to 2% Sec 194C TDS."
            )
            add_alert("REG_META_INDIA_194C_TDS", triggered_by=trig, book_amount=meta_amt)
        else:
            add_alert(
                "REG_META_INDIA_194C_TDS",
                triggered_by=(
                    f"Good news: As a Sole Proprietorship with prior FY turnover Rs {_q(req.prior_fy_turnover_inr)} <= Rs 1 Cr, "
                    "Sec 194C TDS does NOT apply to your Meta India bills (unless covered by audit)."
                ),
                book_amount=meta_amt,
                severity_override=AlertSeverity.LOW,
            )

    # 7. Hard-locked GSTR-3B, IMS 14th trap, Table 12 HSN split (for GST-registered brands)
    if req.gst_registered:
        add_alert(
            "REG_GSTR3B_HARD_LOCK_1A",
            triggered_by="Active GST registration filing GSTR-1 & GSTR-3B.",
        )
        ims_amt = signals.at_risk_gstr2b_itc if (hydrated and signals is not None and signals.at_risk_gstr2b_itc > ZERO) else None
        ims_trig = (
            f"Saved GSTR-2B check shows Rs {ims_amt} credit mismatched or missing in supplier filings."
            if ims_amt is not None
            else "Active GST registration claiming supplier ITC through GSTN IMS."
        )
        add_alert("REG_IMS_14TH_DEEMED_ACCEPT", triggered_by=ims_trig, book_amount=ims_amt)
        add_alert(
            "REG_TABLE12_HSN_SPLIT",
            triggered_by=(
                "6-digit HSN mandatory across B2B/B2C Table 12A/12B (turnover > Rs 5 Cr)."
                if max_turn > FIVE_CRORE
                else "4-digit minimum (6-digit recommended) HSN mandatory in Table 12A/12B."
            ),
        )

    # 8. Sec 17(5) Blocked ITC (ONLY triggered if saved workspace books have blocked Sec 17(5) bills)
    if signals is not None and (signals.has_sec_17_5_bills or signals.blocked_sec_17_5_itc > ZERO):
        add_alert(
            "REG_SEC_17_5_BLOCKED_ITC",
            triggered_by=f"Saved purchase bills have Rs {signals.blocked_sec_17_5_itc} blocked Sec 17(5) GST.",
            book_amount=signals.blocked_sec_17_5_itc,
        )

    # 9. Export LUT Annual Renewal
    if req.gst_registered and has_exports:
        add_alert(
            "REG_EXPORT_LUT_ANNUAL",
            triggered_by=(
                f"Exports active (Rs {_q(req.export_turnover_inr)}) WITHOUT an active Export LUT!"
                if not req.has_export_lut_active
                else f"Active exporter (Rs {_q(req.export_turnover_inr)}): keep annual RFD-11 renewed before Mar 31."
            ),
            book_amount=_q(req.export_turnover_inr) if req.export_turnover_inr > ZERO else None,
            severity_override=AlertSeverity.HIGH if not req.has_export_lut_active else AlertSeverity.LOW,
        )

    # 10. Sec 43B(h) 45-Day Supplier Payment Trap
    if req.buys_from_micro_small_vendors or (signals is not None and signals.has_inventory_or_packaging_bills):
        add_alert(
            "REG_SEC_43BH_45DAY_PAYMENTS",
            triggered_by=(
                "Saved fabric/carton supplier bills detected — check vendor Udyam Micro/Small certificates."
                if (signals is not None and signals.has_inventory_or_packaging_bills)
                else "Brand buys inventory or packaging from Indian Micro/Small suppliers."
            ),
        )

    # 11. April 2025 MSME Limits update
    tier = _classify_msme_tier(
        _q(req.plant_machinery_investment_inr),
        max(_q(req.prior_fy_turnover_inr), _q(req.aato_inr)),
    )
    if tier != MSMETier.LARGE_NOT_MSME:
        add_alert(
            "REG_MSME_APR2025_LIMITS",
            triggered_by=f"Your brand qualifies under April 2025 composite '{tier.value.upper()}' limits.",
        )

    sev_rank = {
        AlertSeverity.CRITICAL: 0,
        AlertSeverity.HIGH: 1,
        AlertSeverity.MEDIUM: 2,
        AlertSeverity.LOW: 3,
    }
    sorted_alerts = tuple(sorted(alerts, key=lambda a: (sev_rank[a.severity], a.rule_id)))
    crit_high = sum(
        1 for a in sorted_alerts if a.severity in {AlertSeverity.CRITICAL, AlertSeverity.HIGH}
    )
    safe_state = SafeEndState.NEEDS_REVIEW if crit_high > 0 else SafeEndState.AUTO_VERIFIED

    summary = (
        f"Triggered {len(sorted_alerts)} compliance alert(s) for {req.brand_name.strip()} "
        f"({crit_high} critical/high priority"
        + ("; synced with saved books)." if hydrated else ").")
    )
    return RegulatoryFeedResult(
        safe_end_state=safe_state,
        brand_name=req.brand_name.strip(),
        hydrated_from_workspace=hydrated,
        total_alerts=len(sorted_alerts),
        critical_or_high_count=crit_high,
        alerts=sorted_alerts,
        plain_english_summary=summary,
    )


def evaluate_govt_schemes(req: ComplianceProfileRequest) -> GovtSchemesResult:
    """Honestly evaluate 7 Indian govt schemes with zero false eligibility or guaranteed-cash hype."""
    norm_state, cat, exceptions = _validate_profile(req, source="govt_schemes")
    if exceptions:
        return GovtSchemesResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            brand_name=req.brand_name.strip(),
            entity_type=req.entity_type,
            msme_tier=MSMETier.MICRO,
            activity_model=req.activity_model,
            exceptions=tuple(exceptions),
            plain_english_summary=f"Blocked: {exceptions[0].narration}",
        )

    schemes_meta = {
        str(s["scheme_id"]): s for s in load_govt_schemes_dataset().get("schemes", [])
    }
    inv_q = _q(req.plant_machinery_investment_inr)
    max_turn = max(_q(req.prior_fy_turnover_inr), _q(req.aato_inr))
    tier = _classify_msme_tier(inv_q, max_turn)
    is_trader = (
        req.activity_model == BusinessActivityModel.PURE_RESELLING_TRADING
        or cat == "pure_online_reseller"
    )
    is_msme = tier != MSMETier.LARGE_NOT_MSME
    is_micro_or_small = tier in {MSMETier.MICRO, MSMETier.SMALL}
    has_exports = req.exports_goods or _q(req.export_turnover_inr) > ZERO

    evaluations: list[GovtSchemeEvaluation] = []

    def add_scheme(
        scheme_id: str,
        *,
        status: SchemeEligibilityStatus,
        direct_savings: Decimal = ZERO,
        cashflow: Decimal = ZERO,
        conditional: Decimal = ZERO,
        blockers: tuple[str, ...] = (),
        steps: tuple[str, ...] = (),
        extra_reality: str = "",
    ) -> None:
        meta = schemes_meta[scheme_id]
        base_reality = str(meta["honest_reality_check"])
        reality = f"{base_reality} {extra_reality}".strip() if extra_reality else base_reality
        evaluations.append(
            GovtSchemeEvaluation(
                scheme_id=scheme_id,
                name=str(meta["name"]),
                authority=str(meta["authority"]),
                status=status,
                benefit_type=str(meta["benefit_type"]),
                verified_direct_savings_inr=_q(direct_savings),
                cashflow_unlocked_inr=_q(cashflow),
                conditional_reimbursement_inr=_q(conditional),
                official_portal_url=str(meta["official_portal_url"]),
                conditions_or_blockers=blockers,
                honest_reality_check=reality,
                action_steps=steps,
            )
        )

    # 1. GST Export LUT (RFD-11)
    gst_export_rate = (
        Decimal("0.05") if cat in REDUCED_5PCT_EXPORT_CATEGORIES else Decimal("0.18")
    )
    export_cashflow = (
        _q(_q(req.export_turnover_inr) * gst_export_rate)
        if (req.gst_registered and has_exports)
        else ZERO
    )
    if not req.gst_registered:
        add_scheme(
            "SCHEME_EXPORT_LUT_RFD11",
            status=SchemeEligibilityStatus.NOT_ELIGIBLE,
            blockers=("Requires active GST registration before Form GST RFD-11 can be filed.",),
            steps=("Obtain GSTIN first via the REG-01 registration check in Money & Tax, More tools, then file RFD-11 immediately.",),
        )
    elif not has_exports:
        add_scheme(
            "SCHEME_EXPORT_LUT_RFD11",
            status=SchemeEligibilityStatus.PARTIALLY_ELIGIBLE_CONDITIONS,
            blockers=("No international D2C exports enabled yet in your brand profile.",),
            steps=("If you turn on Shopify Markets international shipping, file RFD-11 (₹0) first.",),
        )
    else:
        add_scheme(
            "SCHEME_EXPORT_LUT_RFD11",
            status=SchemeEligibilityStatus.ELIGIBLE,
            cashflow=export_cashflow,
            blockers=(
                ("Export LUT not yet marked active — apply immediately before next export shipment.",)
                if not req.has_export_lut_active
                else ("Renew annually before March 31 for the next Financial Year.",)
            ),
            steps=(
                f"Log into gst.gov.in -> Services -> User Services -> Furnish Letter of Undertaking (Form GST RFD-11) to save ~Rs {export_cashflow} in locked IGST.",
            ),
        )

    # 2. Udyam MSME 50% Trademark Govt Fee Rebate (TM-A)
    potential_tm_save = _q(Decimal(req.planned_tm_classes) * Decimal("4500.00"))
    if not is_msme:
        add_scheme(
            "SCHEME_UDYAM_TM_FEE_REBATE",
            status=SchemeEligibilityStatus.NOT_ELIGIBLE,
            blockers=(f"Business exceeds April 2025 MSME Medium cap (Tier: {tier.value}).",),
            steps=("Companies above MSME limits pay the standard Rs 9,000/class TM-A fee unless DPIIT-recognized.",),
        )
    elif req.entity_type == EntityType.PROPRIETORSHIP:
        add_scheme(
            "SCHEME_UDYAM_TM_FEE_REBATE",
            status=SchemeEligibilityStatus.NOT_ELIGIBLE,
            direct_savings=ZERO,
            blockers=(
                "Sole Proprietorships already qualify for the Rs 4,500/class individual TM-A fee even without Udyam.",
            ),
            steps=("Register Udyam for bank lending / vendor proof, not expecting extra Trademark fee reduction.",),
        )
    elif not req.plans_trademark_filing:
        add_scheme(
            "SCHEME_UDYAM_TM_FEE_REBATE",
            status=SchemeEligibilityStatus.PARTIALLY_ELIGIBLE_CONDITIONS,
            direct_savings=ZERO,
            blockers=("Available (Rs 4,500 saved per class) whenever your brand decides to file a Trademark.",),
            steps=("Keep Udyam certificate ready before filing Form TM-A.",),
        )
    else:
        add_scheme(
            "SCHEME_UDYAM_TM_FEE_REBATE",
            status=SchemeEligibilityStatus.ELIGIBLE,
            direct_savings=potential_tm_save,
            blockers=(
                (f"Must obtain free Udyam Certificate BEFORE filing Form TM-A for {req.planned_tm_classes} class(es).",)
                if not req.has_udyam
                else ("Udyam active — upload Udyam certificate on IP India while filing Form TM-A.",)
            ),
            steps=(
                f"1. Register free Udyam (Rs 0) -> 2. Run TM Phonetic Check in Money & Tax, More tools -> 3. File TM-A at Rs 4,500/class (saving Rs {potential_tm_save}).",
            ),
        )

    # 3. MSME Innovative Scheme (IPR Component — up to Rs 10,000/TM)
    max_ipr_reimb = _q(Decimal(req.planned_tm_classes) * Decimal("10000.00"))
    if is_trader:
        add_scheme(
            "SCHEME_MSME_IPR_REIMBURSEMENT",
            status=SchemeEligibilityStatus.NOT_ELIGIBLE,
            blockers=(
                "Pure retail Traders (NIC 47912) are excluded — scheme is strictly for Manufacturing/Service Micro & Small units.",
            ),
            steps=("Do not claim a false Manufacturing NIC just for subsidy; it violates Udyam norms.",),
        )
    elif not is_micro_or_small:
        add_scheme(
            "SCHEME_MSME_IPR_REIMBURSEMENT",
            status=SchemeEligibilityStatus.NOT_ELIGIBLE,
            blockers=(f"Only Micro and Small MSMEs qualify (your tier is {tier.value}).",),
            steps=(),
        )
    elif not req.plans_trademark_filing:
        add_scheme(
            "SCHEME_MSME_IPR_REIMBURSEMENT",
            status=SchemeEligibilityStatus.NOT_ELIGIBLE,
            blockers=("Only applies when filing and obtaining domestic trademark registration.",),
            steps=(),
        )
    else:
        add_scheme(
            "SCHEME_MSME_IPR_REIMBURSEMENT",
            status=SchemeEligibilityStatus.PARTIALLY_ELIGIBLE_CONDITIONS,
            conditional=max_ipr_reimb,
            blockers=(
                "Requires active Udyam Micro/Small non-trader NIC, formal scheme portal application, and active ministry fund window.",
                "Paid post-grant/approval as reimbursement — never treat as upfront cash discount.",
            ),
            steps=(
                "File Form TM-A with Udyam first, then submit reimbursement claim under MSME Innovative (IPR) if the scheme window is open.",
            ),
        )

    # 4. Sec 43B(h) & MSME Samadhaan Payment Shield
    if is_trader or not is_micro_or_small:
        reason = (
            "Pure online Traders (NIC 47912) are excluded from MSME Samadhaan and Sec 43B(h) protection."
            if is_trader
            else f"Medium and Large businesses (your tier: {tier.value}) do not receive Sec 43B(h) / Samadhaan seller protection."
        )
        add_scheme(
            "SCHEME_SEC_43BH_PAYMENT_SHIELD",
            status=SchemeEligibilityStatus.NOT_ELIGIBLE,
            blockers=(reason,),
            steps=("If you purchase from Micro/Small fabric or box makers, still pay them within 45 days so YOUR expenses are not disallowed.",),
        )
    else:
        add_scheme(
            "SCHEME_SEC_43BH_PAYMENT_SHIELD",
            status=SchemeEligibilityStatus.ELIGIBLE,
            blockers=(
                ("Must register on udyamregistration.gov.in under a Manufacturing/Job-Work/Service NIC for buyers to verify.",)
                if not req.has_udyam
                else ("Print your Udyam Number and 'Micro/Small Enterprise' on every B2B wholesale invoice.",)
            ),
            steps=(
                "Display Udyam number on B2B/wholesale invoices so corporate buyers settle within 15-45 days.",
            ),
        )

    # 5. DPIIT Startup India Recognition
    if req.entity_type not in DPIIT_ELIGIBLE_ENTITIES:
        add_scheme(
            "SCHEME_DPIIT_STARTUP_INDIA",
            status=SchemeEligibilityStatus.NOT_ELIGIBLE,
            blockers=(
                f"{req.entity_type.value.replace('_', ' ').title()} is NOT eligible for DPIIT Startup India (only Pvt Ltd, OPC, LLP, or Registered Partnership).",
            ),
            steps=("Use free Udyam MSME instead, or incorporate a Pvt Ltd / OPC / LLP before applying.",),
        )
    elif req.business_age_years >= 10 or max_turn > HUNDRED_CRORE:
        add_scheme(
            "SCHEME_DPIIT_STARTUP_INDIA",
            status=SchemeEligibilityStatus.NOT_ELIGIBLE,
            blockers=("DPIIT Startup India requires entity age < 10 years and turnover <= Rs 100 Crore.",),
            steps=(),
        )
    else:
        partner_note = (
            "Note: Registered Partnerships CANNOT apply for Sec 80-IAC tax holiday (only Pvt Ltd & LLPs incorporated before statutory cut-off)."
            if req.entity_type == EntityType.PARTNERSHIP
            else "Note: Sec 80-IAC 3-year tax holiday requires separate IMB approval (<2% approval rate) and is NOT automatic with DPIIT recognition."
        )
        add_scheme(
            "SCHEME_DPIIT_STARTUP_INDIA",
            status=SchemeEligibilityStatus.PARTIALLY_ELIGIBLE_CONDITIONS,
            blockers=(
                "Requires demonstrating product innovation, improvement, or scalable employment/wealth generation.",
                partner_note,
            ),
            steps=(
                "If your D2C brand has proprietary formulations/tech/patents, apply free on startupindia.gov.in after incorporation.",
            ),
        )

    # 6. CGTMSE Collateral-Free Credit Guarantee
    if not is_micro_or_small:
        add_scheme(
            "SCHEME_CGTMSE_CREDIT_GUARANTEE",
            status=SchemeEligibilityStatus.NOT_ELIGIBLE,
            blockers=(f"CGTMSE covers Micro & Small enterprises only (your tier: {tier.value}).",),
            steps=(),
        )
    else:
        add_scheme(
            "SCHEME_CGTMSE_CREDIT_GUARANTEE",
            status=SchemeEligibilityStatus.PARTIALLY_ELIGIBLE_CONDITIONS,
            blockers=(
                "Requires active Udyam registration, 12-24 months clean GST/bank cashflow history, and bank credit underwriting (annual guarantee fee applies).",
            ),
            steps=(
                "Keep clean reconciled GSTR-3B & bank statements (Money & Tax, Monthly Filing and To-Do) ready when approaching SIDBI/PSBs for working capital.",
            ),
        )

    # 7. RoDTEP Export Duty Remission Scrips
    if not has_exports:
        add_scheme(
            "SCHEME_RODTEP_EXPORT_SCRIPS",
            status=SchemeEligibilityStatus.NOT_ELIGIBLE,
            blockers=("Brand does not currently export physical goods.",),
            steps=(),
        )
    else:
        add_scheme(
            "SCHEME_RODTEP_EXPORT_SCRIPS",
            status=SchemeEligibilityStatus.PARTIALLY_ELIGIBLE_CONDITIONS,
            blockers=(
                "Must ship under formal ICEGATE Shipping Bill with 'RoDTEP = Y' declaration on eligible HSN schedules (not informal courier drops).",
            ),
            steps=(
                "Verify your product HSN's RoDTEP rate and ensure your customs broker declares RoDTEP on every export Shipping Bill.",
            ),
        )

    total_direct = _q(sum((e.verified_direct_savings_inr for e in evaluations), ZERO))
    total_cashflow = _q(sum((e.cashflow_unlocked_inr for e in evaluations), ZERO))
    total_cond = _q(sum((e.conditional_reimbursement_inr for e in evaluations), ZERO))
    eligible_cnt = sum(1 for e in evaluations if e.status == SchemeEligibilityStatus.ELIGIBLE)
    cond_cnt = sum(
        1 for e in evaluations if e.status == SchemeEligibilityStatus.PARTIALLY_ELIGIBLE_CONDITIONS
    )
    not_elig_cnt = sum(1 for e in evaluations if e.status == SchemeEligibilityStatus.NOT_ELIGIBLE)

    warnings: list[str] = []
    unclaimed_udyam_tm = (
        is_msme
        and req.entity_type in CORPORATE_OR_FIRM_ENTITIES
        and req.plans_trademark_filing
        and not req.has_udyam
        and total_direct > ZERO
    )
    missing_export_lut = req.gst_registered and has_exports and not req.has_export_lut_active

    if unclaimed_udyam_tm:
        warnings.append(
            f"Register free Udyam MSME BEFORE filing Form TM-A to unlock Rs {total_direct} direct govt fee savings."
        )
    if missing_export_lut:
        warnings.append(
            f"File free Export LUT (RFD-11) before shipping exports to keep Rs {total_cashflow} IGST out of cash lock-up."
        )

    safe_state = (
        SafeEndState.NEEDS_REVIEW
        if (unclaimed_udyam_tm or missing_export_lut)
        else SafeEndState.AUTO_VERIFIED
    )
    summary = (
        f"{eligible_cnt} scheme(s) ready, {cond_cnt} conditional, {not_elig_cnt} honestly not applicable. "
        f"Verified direct fee savings: Rs {total_direct}; Export cash-flow preserved: Rs {total_cashflow}; "
        f"Conditional post-grant max: Rs {total_cond}."
    )

    return GovtSchemesResult(
        safe_end_state=safe_state,
        brand_name=req.brand_name.strip(),
        entity_type=req.entity_type,
        msme_tier=tier,
        activity_model=req.activity_model,
        total_direct_savings_inr=total_direct,
        total_cashflow_unlocked_inr=total_cashflow,
        total_conditional_reimbursement_inr=total_cond,
        eligible_count=eligible_cnt,
        conditional_count=cond_cnt,
        not_eligible_count=not_elig_cnt,
        schemes=tuple(evaluations),
        warnings=tuple(warnings),
        plain_english_summary=summary,
    )


def build_compliance_overview(
    req: ComplianceProfileRequest,
    *,
    workspace_state: WorkspaceStateResponse | None = None,
) -> ComplianceOverviewResult:
    """Run Calendar + Regulatory Alerts + Honest Schemes together with optional workspace hydration."""
    active_req = req
    if req.use_workspace_books and workspace_state is not None:
        signals = extract_workspace_signals(workspace_state)
        active_req = req.model_copy(update={"workspace_signals": signals})

    effective_signals = active_req.workspace_signals or WorkspaceComplianceSignals()
    cal = build_compliance_calendar(active_req)
    feed = evaluate_regulatory_alerts(active_req)
    schemes = evaluate_govt_schemes(active_req)

    tier = schemes.msme_tier
    if (
        cal.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK
        or feed.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK
        or schemes.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK
    ):
        overall = SafeEndState.HARD_INTEGRITY_BLOCK
        top_ex = (
            cal.exceptions
            or feed.exceptions
            or schemes.exceptions
        )
        summary = top_ex[0].narration if top_ex else "Blocked by invalid brand profile inputs."
    elif (
        cal.safe_end_state == SafeEndState.NEEDS_REVIEW
        or feed.safe_end_state == SafeEndState.NEEDS_REVIEW
        or schemes.safe_end_state == SafeEndState.NEEDS_REVIEW
    ):
        overall = SafeEndState.NEEDS_REVIEW
        summary = (
            f"{cal.total_deadlines} upcoming deadline(s) ({cal.urgent_count} urgent), "
            f"{feed.critical_or_high_count} high-priority regulatory alert(s), "
            f"Rs {schemes.total_direct_savings_inr} verified fee savings + Rs {schemes.total_cashflow_unlocked_inr} LUT cash-flow ready."
        )
    else:
        overall = SafeEndState.AUTO_VERIFIED
        summary = (
            f"All clear: {cal.total_deadlines} scheduled deadline(s), "
            f"{feed.total_alerts} informational notice(s), and honest scheme eligibility verified."
        )

    merged_ex = cal.exceptions or feed.exceptions or schemes.exceptions
    return ComplianceOverviewResult(
        safe_end_state=overall,
        brand_name=active_req.brand_name.strip(),
        entity_type=active_req.entity_type,
        brand_state=cal.brand_state,
        msme_tier=tier,
        workspace_signals=effective_signals,
        calendar=cal,
        regulatory_feed=feed,
        govt_schemes=schemes,
        exceptions=merged_ex,
        plain_english_summary=summary,
    )
