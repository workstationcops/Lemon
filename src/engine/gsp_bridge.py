"""Deterministic GST return preparation (GSTR-1/1A/2B/3B, IMS & Rule 26(1)).

Pure symbolic Decimal engine (zero AI/HTTP imports, zero floats). It prepares figures and offline
JSON files only: the founder or their CA uploads and files them on gst.gov.in.
Implements Indian GST statutory mechanics (2025-2026):
- Rule 26(1) Director/Designated Partner Class 3 DSC vs Prop/Partnership EVC + Rule 67A Nil exception
- Invoice Management System (IMS) recomputation: Accept / Reject / Pending / No Action,
  Sec 17(5) full credit in Table 4(A)(5) and permanent reversal in Table 4(B)(1) (CBIC Circular
  170/02/2022), separate RCM routing (Table 3.1(d) + 4(A)(3)), IMS Pending allowed on Credit
  Notes within the statutory time limit/RCM forbidden, and per-head Table 4(B)(2) CN reversal
- July 2025+ Hard-Locked GSTR-3B Table 3.1 & single-use Form GSTR-1A amendment flow
- Rule 88A / Sec 49(5) IGST-first utilization (zero CGST<->SGST cross-use) + Sec 49(4) Cash-only RCM
- Rule 88D (DRC-01C) excess ITC block & Sec 37(5)/39(11) 3-year time-bar block
"""

from __future__ import annotations

import json
import re
from datetime import date
from decimal import Decimal
from src.paths import get_resource_root
from typing import Any

from src.engine.gst import (
    FIVE_CRORE_INR,
    GST_STATE_PREFIX_MAP,
    _is_safe_decimal,
    _q,
    validate_gstin,
    validate_hsn_digits,
)
from src.engine.gstr2b import month_year_label
from src.export.gstn_gstr1 import (
    build_gstn_gstr1_payload,
    infer_gst_rate_pct,
)
from src.export.gstn_gstr3b import (
    build_gstn_gstr3b_payload,
    compute_table_3_2_inter_sup,
)
from src.schema import (
    EntityType,
    GSPAuthMode,
    GSPFilingPrepareRequest,
    GSPFilingPrepareResult,
    GSPOutwardSupplyLine,
    GSTR2BTaxHeads,
    GSTR3BCashUtilization,
    IMSAction,
    IMSDocumentType,
    IMSProcessedItem,
    IMSRecomputeRequest,
    IMSRecomputeResult,
    ReconciliationException,
    Rule26AuthRoutingResult,
    SafeEndState,
    TriageBucket,
)

ZERO = Decimal("0.00")
RETURN_PERIOD_RE = re.compile(r"^(0[1-9]|1[0-2])(20[0-9]{2})$")
VALID_SUPPLY_KINDS = frozenset(
    {
        "b2b",
        "b2c",
        "cdnr_credit_note",
        "cdnr_debit_note",
        "cdnur_credit_note",
        "cdnur_debit_note",
        "exp_wp",
        "exp_wop",
        "exempt",
        "nil_rated",
        "nil_rated_return",
        "non_gst",
    }
)
DSC_MANDATORY_ENTITIES = frozenset(
    {EntityType.PRIVATE_LIMITED, EntityType.OPC, EntityType.LLP}
)

ROOT = get_resource_root()
SAMPLE_GSP_BUNDLE_PATH = ROOT / "datasets" / "sample_gsp_filing" / "gsp_dec_2026_bundle.json"

GSP_COMPLIANCE_NOTE = (
    "Lemon prepares your GST figures and offline JSON files. It does not file returns: "
    "you or your CA upload them on gst.gov.in."
)


def load_sample_gsp_bundle() -> dict[str, Any]:
    """Load the sample Dec 2026 D2C GSP filing & IMS bundle using exact string numbers."""
    raw = SAMPLE_GSP_BUNDLE_PATH.read_text(encoding="utf-8")
    return json.loads(raw, parse_float=str, parse_int=str)


def validate_return_period(
    return_period: str,
    as_of_date: date,
) -> tuple[bool, str | None, str | None]:
    """Validate MMYYYY GST return period and enforce 3-year Section 37(5)/39(11) time-bar."""
    cleaned = return_period.strip()
    m = RETURN_PERIOD_RE.match(cleaned)
    if not m:
        return (
            False,
            "INVALID_RETURN_PERIOD",
            f"Return period '{return_period}' must be MMYYYY (e.g. '122026').",
        )
    month = int(m.group(1))
    year = int(m.group(2))
    if (year, month) < (2017, 7):
        return (
            False,
            "PRE_GST_ERA_RETURN_PERIOD",
            f"Return period '{cleaned}' predates India's GST launch (072017).",
        )

    due_year = year + 1 if month == 12 else year
    due_month = 1 if month == 12 else month + 1
    time_bar_expiry = date(due_year + 3, due_month, 20)
    if as_of_date > time_bar_expiry:
        return (
            False,
            "GST_3YEAR_TIME_BAR_EXPIRED",
            f"Return period '{cleaned}' is past GST's 3-year statutory time-bar "
            f"(Sec 37(5)/39(11); expired after {time_bar_expiry.isoformat()}).",
        )
    return True, None, None


def evaluate_rule26_auth_routing(
    entity_type: EntityType,
    requested_auth_mode: GSPAuthMode,
    *,
    is_nil_return: bool = False,
) -> tuple[Rule26AuthRoutingResult, list[ReconciliationException]]:
    """Enforce CGST Rule 26(1) DSC vs EVC signing rules + Rule 67A Nil return exception."""
    exceptions: list[ReconciliationException] = []
    allowed: tuple[GSPAuthMode, ...]

    if entity_type in DSC_MANDATORY_ENTITIES and not is_nil_return:
        allowed = (GSPAuthMode.DSC_CLASS3,)
        dsc_mandatory = True
        nil_exception = False
        valid = requested_auth_mode == GSPAuthMode.DSC_CLASS3
        if valid:
            guidance = (
                f"Rule 26(1) Verified: {entity_type.value.replace('_', ' ').title()} non-Nil GST returns "
                "require a Director / Designated Partner Class 3 USB DSC token when filed on gst.gov.in."
            )
        else:
            guidance = (
                f"Blocked under CGST Rule 26(1): {entity_type.value.replace('_', ' ').title()} CANNOT file "
                "non-Nil GSTR-1 / 1A / 3B via EVC OTP. Switch to Director Class 3 DSC."
            )
            exceptions.append(
                ReconciliationException(
                    source="gsp_bridge",
                    code="RULE_26_1_DSC_REQUIRED",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=guidance,
                )
            )
    elif entity_type in DSC_MANDATORY_ENTITIES and is_nil_return:
        allowed = (GSPAuthMode.DSC_CLASS3, GSPAuthMode.EVC_OTP)
        dsc_mandatory = False
        nil_exception = True
        valid = True
        guidance = (
            "Rule 67A Nil Return Exception Active: Zero outward tax, zero RCM, and zero ITC/reversals — "
            "even a Company/LLP may verify this Nil return via EVC SMS/OTP."
        )
    else:
        allowed = (GSPAuthMode.DSC_CLASS3, GSPAuthMode.EVC_OTP)
        dsc_mandatory = False
        nil_exception = False
        valid = True
        guidance = (
            f"Rule 26(1) Verified: {entity_type.value.replace('_', ' ').title()} may sign via EVC Aadhaar/Bank OTP "
            "or Class 3 DSC."
        )

    return (
        Rule26AuthRoutingResult(
            entity_type=entity_type,
            requested_auth_mode=requested_auth_mode,
            allowed_auth_modes=allowed,
            dsc_mandatory=dsc_mandatory,
            nil_return_evc_exception=nil_exception,
            routing_valid=valid,
            plain_english_guidance=guidance,
        ),
        exceptions,
    )


def recompute_ims_to_gstr2b(request: IMSRecomputeRequest) -> IMSRecomputeResult:
    """Recompute GSTR-2B net ITC deterministically from supplier IMS actions."""
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    rec_chk = validate_gstin(request.recipient_gstin)
    if not rec_chk.valid:
        exceptions.append(
            ReconciliationException(
                source="gsp_ims",
                code="INVALID_RECIPIENT_GSTIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Invalid taxpayer GSTIN '{request.recipient_gstin}': {rec_chk.error}",
            )
        )

    rp_ok, rp_code, rp_msg = validate_return_period(request.return_period, request.as_of_date)
    if not rp_ok and rp_code and rp_msg:
        exceptions.append(
            ReconciliationException(
                source="gsp_ims",
                code=rp_code,
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=rp_msg,
            )
        )

    seen_ids: set[str] = set()
    accepted_count = 0
    rejected_count = 0
    pending_count = 0
    no_action_risk_count = 0

    igst_net = ZERO
    cgst_net = ZERO
    sgst_net = ZERO
    ims_rcm_igst = ZERO
    ims_rcm_cgst = ZERO
    ims_rcm_sgst = ZERO
    table_4d1_i = ZERO
    table_4d1_c = ZERO
    table_4d1_s = ZERO
    table_4d1 = ZERO
    table_4b1_i = ZERO
    table_4b1_c = ZERO
    table_4b1_s = ZERO
    table_4b1 = ZERO
    held_pending = ZERO
    processed_items: list[IMSProcessedItem] = []

    for rec in request.records:
        clean_id = rec.ims_id.strip()
        if clean_id in seen_ids:
            msg = f"Duplicate IMS record ID '{clean_id}'."
            exceptions.append(
                ReconciliationException(
                    source="gsp_ims",
                    code="DUPLICATE_IMS_ID",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )
            continue
        seen_ids.add(clean_id)

        sup_chk = validate_gstin(rec.supplier_gstin)
        if not sup_chk.valid:
            msg = f"IMS {clean_id} ({rec.invoice_no}): Invalid supplier GSTIN '{rec.supplier_gstin}' ({sup_chk.error})."
            exceptions.append(
                ReconciliationException(
                    source="gsp_ims",
                    code="INVALID_SUPPLIER_GSTIN",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )
            continue

        if (
            not _is_safe_decimal(rec.taxable_value)
            or not _is_safe_decimal(rec.cgst)
            or not _is_safe_decimal(rec.sgst)
            or not _is_safe_decimal(rec.igst)
            or rec.taxable_value < ZERO
            or rec.cgst < ZERO
            or rec.sgst < ZERO
            or rec.igst < ZERO
        ):
            msg = f"IMS {clean_id} ({rec.invoice_no}) contains negative or unsafe tax figures."
            exceptions.append(
                ReconciliationException(
                    source="gsp_ims",
                    code="INVALID_IMS_TAX_AMOUNT",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )
            continue

        inv_igst = _q(rec.igst)
        inv_cgst = _q(rec.cgst)
        inv_sgst = _q(rec.sgst)
        inv_tax = _q(inv_igst + inv_cgst + inv_sgst)

        # Pending is forbidden on RCM invoices, and on Credit Notes past the statutory time limit.
        # Since Oct 2025 GSTN allows recipients to keep Credit Notes PENDING for one tax period.
        cn_pending_expired = False
        if (
            rec.action == IMSAction.PENDING
            and rec.doc_type == IMSDocumentType.ORIGINAL_CREDIT_NOTE
        ):
            # Sec 34(2) CGST Act: credit note deadline is 30 November following the invoice FY.
            fy_end_year = (
                rec.invoice_date.year + 1
                if rec.invoice_date.month >= 4
                else rec.invoice_date.year
            )
            cn_deadline = date(fy_end_year, 11, 30)
            cn_pending_expired = request.as_of_date > cn_deadline
        if rec.action == IMSAction.PENDING and (
            rec.doc_type == IMSDocumentType.RCM_INVOICE or cn_pending_expired
        ):
            if rec.doc_type == IMSDocumentType.RCM_INVOICE:
                msg = (
                    f"Blocked IMS {clean_id} ({rec.invoice_no}): GSTN IMS rules forbid 'Pending' action "
                    "on an RCM invoice (you pay cash tax yourself). Choose Accept or Reject."
                )
            else:
                msg = (
                    f"Blocked IMS {clean_id} ({rec.invoice_no}): this Credit Note is past the "
                    "statutory time limit under Sec 34(2) / GSTN IMS — it cannot stay Pending. "
                    "Choose Accept or Reject."
                )
            exceptions.append(
                ReconciliationException(
                    source="gsp_ims",
                    code="IMS_PENDING_FORBIDDEN_ON_CN_OR_RCM",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=inv_tax,
                    narration=msg,
                    metadata={"ims_id": clean_id},
                )
            )
            processed_items.append(
                IMSProcessedItem(
                    ims_id=clean_id,
                    supplier_gstin=rec.supplier_gstin,
                    supplier_name=rec.supplier_name,
                    invoice_no=rec.invoice_no,
                    doc_type=rec.doc_type,
                    action=rec.action,
                    effective_2b_status="blocked",
                    net_itc_impact=ZERO,
                    warning=msg,
                )
            )
            continue

        # Reject action
        if rec.action == IMSAction.REJECT:
            rejected_count += 1
            item_warn = ""
            if rec.doc_type == IMSDocumentType.ORIGINAL_CREDIT_NOTE:
                item_warn = (
                    f"Rejected Credit Note {rec.invoice_no} (Rs {inv_tax}): GSTN automatically adds "
                    f"Rs {inv_tax} back to {rec.supplier_name or rec.supplier_gstin}'s GSTR-3B liability next month."
                )
                warnings.append(item_warn)
                exceptions.append(
                    ReconciliationException(
                        source="gsp_ims",
                        code="IMS_CN_REJECT_SUPPLIER_LIABILITY_WARNING",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=inv_tax,
                        narration=item_warn,
                        metadata={"ims_id": clean_id},
                    )
                )
            processed_items.append(
                IMSProcessedItem(
                    ims_id=clean_id,
                    supplier_gstin=rec.supplier_gstin,
                    supplier_name=rec.supplier_name,
                    invoice_no=rec.invoice_no,
                    doc_type=rec.doc_type,
                    action=rec.action,
                    effective_2b_status="excluded_rejected",
                    net_itc_impact=ZERO,
                    warning=item_warn,
                )
            )
            continue

        # Pending action (allowed on regular B2B invoices, Debit Notes & Credit Notes within time limit)
        if rec.action == IMSAction.PENDING:
            pending_count += 1
            held_pending = _q(held_pending + inv_tax)
            if rec.doc_type == IMSDocumentType.ORIGINAL_CREDIT_NOTE:
                fy_end_year = (
                    rec.invoice_date.year + 1
                    if rec.invoice_date.month >= 4
                    else rec.invoice_date.year
                )
                cn_deadline = date(fy_end_year, 11, 30)
                item_warn = (
                    f"Credit Note Pending ({rec.invoice_no}, Rs {inv_tax}): kept PENDING in IMS — "
                    "it can carry to the next tax period, but you must act on it within the GSTN "
                    f"time limit (statutory deadline {cn_deadline.isoformat()})."
                )
            else:
                item_warn = (
                    f"Held Pending ({rec.invoice_no}, Rs {inv_tax}): Temporarily excluded from this month's "
                    "GSTR-2B ITC while awaiting vendor correction."
                )
            if rec.books_tax_expected is not None and _q(rec.books_tax_expected) != inv_tax:
                item_warn += f" (Books expect Rs {_q(rec.books_tax_expected)} vs supplier Rs {inv_tax}.)"
            warnings.append(item_warn)
            processed_items.append(
                IMSProcessedItem(
                    ims_id=clean_id,
                    supplier_gstin=rec.supplier_gstin,
                    supplier_name=rec.supplier_name,
                    invoice_no=rec.invoice_no,
                    doc_type=rec.doc_type,
                    action=rec.action,
                    effective_2b_status="held_pending_next_month",
                    net_itc_impact=ZERO,
                    warning=item_warn,
                )
            )
            continue

        # Check unrecognized NO_ACTION deemed-accept risk BEFORE Sec 17(5) or RCM branching!
        deemed_risk = rec.action == IMSAction.NO_ACTION and not rec.books_matched
        risk_warn = ""
        if deemed_risk:
            no_action_risk_count += 1
            action_tip = (
                "Reject before GSTR-2B locks on the 14th."
                if rec.doc_type
                in {IMSDocumentType.ORIGINAL_CREDIT_NOTE, IMSDocumentType.RCM_INVOICE}
                else "Reject or move to Pending before GSTR-2B locks on the 14th."
            )
            risk_warn = (
                f"IMS 14th Deemed-Accept Trap ({rec.invoice_no}, {rec.supplier_name or rec.supplier_gstin}, Rs {inv_tax}): "
                f"Not in your purchase books! {action_tip}"
            )
            warnings.append(risk_warn)
            exceptions.append(
                ReconciliationException(
                    source="gsp_ims",
                    code="IMS_DEEMED_ACCEPT_RISK",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=inv_tax,
                    narration=risk_warn,
                    metadata={"ims_id": clean_id},
                )
            )

        # Sec 17(5) Blocked Credit: CBIC Circular 170/02/2022 says show FULL ITC in
        # Table 4(A)(5), then reverse it in Table 4(B)(1) (RUL). Net ITC impact is ZERO.
        if rec.sec_17_5_ineligible:
            if rec.action == IMSAction.ACCEPT:
                accepted_count += 1
            table_4d1_i = _q(table_4d1_i + inv_igst)
            table_4d1_c = _q(table_4d1_c + inv_cgst)
            table_4d1_s = _q(table_4d1_s + inv_sgst)
            table_4d1 = _q(table_4d1_i + table_4d1_c + table_4d1_s)
            table_4b1_i = _q(table_4b1_i + inv_igst)
            table_4b1_c = _q(table_4b1_c + inv_cgst)
            table_4b1_s = _q(table_4b1_s + inv_sgst)
            table_4b1 = _q(table_4b1_i + table_4b1_c + table_4b1_s)
            sec17_warn = (
                f"Sec 17(5) Blocked ({rec.invoice_no}, Rs {inv_tax}): Food/personal supply — "
                "full ITC is shown in GSTR-3B Table 4(A)(5) and permanently reversed in "
                "Table 4(B)(1) (CBIC Circular 170/02/2022), leaving zero claimable credit."
            )
            item_warn = f"{risk_warn} {sec17_warn}".strip() if risk_warn else sec17_warn
            warnings.append(sec17_warn)
            processed_items.append(
                IMSProcessedItem(
                    ims_id=clean_id,
                    supplier_gstin=rec.supplier_gstin,
                    supplier_name=rec.supplier_name,
                    invoice_no=rec.invoice_no,
                    doc_type=rec.doc_type,
                    action=rec.action,
                    effective_2b_status=(
                        "deemed_accepted_risk"
                        if deemed_risk
                        else "sec17_5_reversed_4b1"
                    ),
                    net_itc_impact=ZERO,
                    ineligible_sec_17_5_amount=inv_tax,
                    warning=item_warn,
                )
            )
            continue

        # IMS RCM Invoice: feeds Table 3.1(d) Cash RCM + Table 4(A)(3) RCM ITC (NEVER Table 4(A)(5)!)
        if rec.doc_type == IMSDocumentType.RCM_INVOICE:
            if rec.action == IMSAction.ACCEPT:
                accepted_count += 1
            ims_rcm_igst = _q(ims_rcm_igst + inv_igst)
            ims_rcm_cgst = _q(ims_rcm_cgst + inv_cgst)
            ims_rcm_sgst = _q(ims_rcm_sgst + inv_sgst)
            rcm_warn = (
                f"IMS Reverse Charge ({rec.invoice_no}, Rs {inv_tax}): Routed to Table 3.1(d) Cash RCM "
                "and Table 4(A)(3) RCM ITC (excluded from regular Table 4(A)(5))."
            )
            item_warn = f"{risk_warn} {rcm_warn}".strip() if risk_warn else rcm_warn
            warnings.append(rcm_warn)
            processed_items.append(
                IMSProcessedItem(
                    ims_id=clean_id,
                    supplier_gstin=rec.supplier_gstin,
                    supplier_name=rec.supplier_name,
                    invoice_no=rec.invoice_no,
                    doc_type=rec.doc_type,
                    action=rec.action,
                    effective_2b_status=(
                        "deemed_accepted_risk" if deemed_risk else "rcm_cash_and_4a3"
                    ),
                    net_itc_impact=inv_tax,
                    warning=item_warn,
                )
            )
            continue

        if rec.action == IMSAction.ACCEPT:
            accepted_count += 1

        if deemed_risk:
            status_tag = "deemed_accepted_risk"
            item_warn = risk_warn
        else:
            status_tag = "included_eligible"
            item_warn = ""
            if rec.action == IMSAction.ACCEPT and not rec.books_matched:
                item_warn = (
                    f"Invoice {rec.invoice_no} (Rs {inv_tax} GST) is in your GST credit file "
                    "but not among your bills. Add the bill first."
                )
                warnings.append(item_warn)

        sign = Decimal("-1") if rec.doc_type == IMSDocumentType.ORIGINAL_CREDIT_NOTE else Decimal("1")
        igst_net = _q(igst_net + sign * inv_igst)
        cgst_net = _q(cgst_net + sign * inv_cgst)
        sgst_net = _q(sgst_net + sign * inv_sgst)

        processed_items.append(
            IMSProcessedItem(
                ims_id=clean_id,
                supplier_gstin=rec.supplier_gstin,
                supplier_name=rec.supplier_name,
                invoice_no=rec.invoice_no,
                doc_type=rec.doc_type,
                action=rec.action,
                effective_2b_status=status_tag,
                net_itc_impact=_q(sign * inv_tax),
                warning=item_warn,
            )
        )

    # Track per-head Table 4(B)(2) CN reversals so CGST & SGST reversals NEVER cross-offset!
    rev_igst = ZERO
    rev_cgst = ZERO
    rev_sgst = ZERO
    if igst_net < ZERO:
        rev_igst = abs(igst_net)
        igst_net = ZERO
    if cgst_net < ZERO:
        rev_cgst = abs(cgst_net)
        cgst_net = ZERO
    if sgst_net < ZERO:
        rev_sgst = abs(sgst_net)
        sgst_net = ZERO

    reversal_4b2 = _q(rev_igst + rev_cgst + rev_sgst)
    net_2b_itc = _q(igst_net + cgst_net + sgst_net)
    ims_rcm_total = _q(ims_rcm_igst + ims_rcm_cgst + ims_rcm_sgst)

    has_hard = any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exceptions)
    has_review = bool(exceptions) or pending_count > 0 or no_action_risk_count > 0
    if has_hard:
        state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif has_review:
        state = SafeEndState.NEEDS_REVIEW
    else:
        state = SafeEndState.AUTO_VERIFIED

    summary = (
        f"IMS Recomputed GSTR-2B Net ITC: Rs {net_2b_itc} "
        f"(IGST Rs {igst_net}, CGST Rs {cgst_net}, SGST Rs {sgst_net}); "
        f"IMS RCM Table 4(A)(3) Rs {ims_rcm_total}, Table 4(B)(1) Sec 17(5) Reversal Rs {table_4b1}, "
        f"Table 4(D)(1) legacy Ineligible Rs {table_4d1}, Held Pending Rs {held_pending}"
        + (f", Deemed-Accept Risks: {no_action_risk_count}." if no_action_risk_count else ".")
    )

    return IMSRecomputeResult(
        safe_end_state=state,
        recipient_gstin=request.recipient_gstin.strip().upper(),
        return_period=request.return_period.strip(),
        total_records=len(processed_items),
        accepted_count=accepted_count,
        rejected_count=rejected_count,
        pending_count=pending_count,
        no_action_risk_count=no_action_risk_count,
        recomputed_2b_igst=igst_net,
        recomputed_2b_cgst=cgst_net,
        recomputed_2b_sgst=sgst_net,
        recomputed_2b_net_itc=net_2b_itc,
        ims_rcm_igst=ims_rcm_igst,
        ims_rcm_cgst=ims_rcm_cgst,
        ims_rcm_sgst=ims_rcm_sgst,
        ims_rcm_total=ims_rcm_total,
        table_4b2_igst_reversal=rev_igst,
        table_4b2_cgst_reversal=rev_cgst,
        table_4b2_sgst_reversal=rev_sgst,
        table_4b2_itc_reversal=reversal_4b2,
        table_4b1_igst_reversal=table_4b1_i,
        table_4b1_cgst_reversal=table_4b1_c,
        table_4b1_sgst_reversal=table_4b1_s,
        table_4b1_sec_17_5_reversal=table_4b1,
        table_4d1_ineligible_itc=table_4d1,
        table_4d1_igst=table_4d1_i,
        table_4d1_cgst=table_4d1_c,
        table_4d1_sgst=table_4d1_s,
        held_pending_itc=held_pending,
        items=tuple(processed_items),
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )


def compute_gstr3b_utilization(
    *,
    output_igst: Decimal,
    output_cgst: Decimal,
    output_sgst: Decimal,
    rcm_igst: Decimal,
    itc_igst: Decimal,
    itc_cgst: Decimal,
    itc_sgst: Decimal,
    table_4a3_rcm_itc: Decimal,
    table_4a5_eligible_itc: Decimal,
    table_4b2_reversal: Decimal = ZERO,
    table_4b2_igst_reversal: Decimal = ZERO,
    table_4b2_cgst_reversal: Decimal = ZERO,
    table_4b2_sgst_reversal: Decimal = ZERO,
    table_4b1_sec_17_5_reversal: Decimal = ZERO,
    table_4d1_ineligible: Decimal = ZERO,
    rcm_cgst: Decimal = ZERO,
    rcm_sgst: Decimal = ZERO,
    opening_itc_igst: Decimal = ZERO,
    opening_itc_cgst: Decimal = ZERO,
    opening_itc_sgst: Decimal = ZERO,
    table_4a1_import_goods_itc: Decimal = ZERO,
    table_4a4_isd_itc: Decimal = ZERO,
    table_4a2_import_services_itc: Decimal = ZERO,
) -> GSTR3BCashUtilization:
    """Apply Sec 49(5) + Rule 88A IGST-first offset & Sec 49(4) mandatory Cash RCM.

    Strictly forbids CGST <-> SGST cross-utilization for BOTH outward offset and 4(B)(2) reversals.
    Supports opening Electronic Credit Ledger balances carried forward from prior periods.
    """
    rem_out_i = max(ZERO, _q(output_igst))
    rem_out_c = max(ZERO, _q(output_cgst))
    rem_out_s = max(ZERO, _q(output_sgst))
    rcm_i_cash = max(ZERO, _q(rcm_igst))
    rcm_c_cash = max(ZERO, _q(rcm_cgst))
    rcm_s_cash = max(ZERO, _q(rcm_sgst))

    open_i = max(ZERO, _q(opening_itc_igst))
    open_c = max(ZERO, _q(opening_itc_cgst))
    open_s = max(ZERO, _q(opening_itc_sgst))

    avail_i = _q(open_i + max(ZERO, _q(itc_igst)))
    avail_c = _q(open_c + max(ZERO, _q(itc_cgst)))
    avail_s = _q(open_s + max(ZERO, _q(itc_sgst)))
    initial_avail_i = avail_i
    initial_avail_c = avail_c
    initial_avail_s = avail_s

    rev_i = max(ZERO, _q(table_4b2_igst_reversal))
    rev_c = max(ZERO, _q(table_4b2_cgst_reversal))
    rev_s = max(ZERO, _q(table_4b2_sgst_reversal))
    split_sum = _q(rev_i + rev_c + rev_s)
    # Fallback for direct unit-test callers supplying only scalar table_4b2_reversal
    if split_sum == ZERO and table_4b2_reversal > ZERO:
        rev_i = _q(table_4b2_reversal)
        total_4b2 = rev_i
    else:
        total_4b2 = max(split_sum, _q(table_4b2_reversal))

    # Apply per-head 4(B)(2) reversals ONLY against their matching ITC head (excess -> cash on same head)
    ded_i = min(rev_i, avail_i)
    avail_i = _q(avail_i - ded_i)
    excess_4b2_i = _q(rev_i - ded_i)

    ded_c = min(rev_c, avail_c)
    avail_c = _q(avail_c - ded_c)
    excess_4b2_c = _q(rev_c - ded_c)

    ded_s = min(rev_s, avail_s)
    avail_s = _q(avail_s - ded_s)
    excess_4b2_s = _q(rev_s - ded_s)

    # Step 1 (Rule 88A Mandatory): Exhaust IGST ITC on IGST -> CGST -> SGST FIRST
    rem_i = avail_i
    igst_for_i = min(rem_i, rem_out_i)
    rem_out_i = _q(rem_out_i - igst_for_i)
    rem_i = _q(rem_i - igst_for_i)

    igst_for_c = min(rem_i, rem_out_c)
    rem_out_c = _q(rem_out_c - igst_for_c)
    rem_i = _q(rem_i - igst_for_c)

    igst_for_s = min(rem_i, rem_out_s)
    rem_out_s = _q(rem_out_s - igst_for_s)
    rem_i = _q(rem_i - igst_for_s)

    # Step 2: CGST ITC -> IGST (if any left) then CGST ONLY (NEVER SGST!)
    rem_c = avail_c
    cgst_for_i = min(rem_c, rem_out_i)
    rem_out_i = _q(rem_out_i - cgst_for_i)
    rem_c = _q(rem_c - cgst_for_i)

    cgst_for_c = min(rem_c, rem_out_c)
    rem_out_c = _q(rem_out_c - cgst_for_c)
    rem_c = _q(rem_c - cgst_for_c)

    # Step 3: SGST ITC -> IGST (if any left) then SGST ONLY (NEVER CGST!)
    rem_s = avail_s
    sgst_for_i = min(rem_s, rem_out_i)
    rem_out_i = _q(rem_out_i - sgst_for_i)
    rem_s = _q(rem_s - sgst_for_i)

    sgst_for_s = min(rem_s, rem_out_s)
    rem_out_s = _q(rem_out_s - sgst_for_s)
    rem_s = _q(rem_s - sgst_for_s)

    used_on_i = _q(igst_for_i + cgst_for_i + sgst_for_i)
    used_on_c = _q(igst_for_c + cgst_for_c)
    used_on_s = _q(igst_for_s + sgst_for_s)

    cash_i = _q(rem_out_i + excess_4b2_i)
    cash_c = _q(rem_out_c + excess_4b2_c + rcm_c_cash)
    cash_s = _q(rem_out_s + excess_4b2_s + rcm_s_cash)
    total_rcm_cash = _q(rcm_i_cash + rcm_c_cash + rcm_s_cash)
    total_cash = _q(cash_i + cash_c + cash_s + rcm_i_cash)

    return GSTR3BCashUtilization(
        output_igst=max(ZERO, _q(output_igst)),
        output_cgst=max(ZERO, _q(output_cgst)),
        output_sgst=max(ZERO, _q(output_sgst)),
        rcm_igst_cash_mandatory=rcm_i_cash,
        rcm_cgst_cash_mandatory=rcm_c_cash,
        rcm_sgst_cash_mandatory=rcm_s_cash,
        itc_igst_available=initial_avail_i,
        itc_cgst_available=initial_avail_c,
        itc_sgst_available=initial_avail_s,
        itc_used_on_igst=used_on_i,
        itc_used_on_cgst=used_on_c,
        itc_used_on_sgst=used_on_s,
        cash_payable_igst=cash_i,
        cash_payable_cgst=cash_c,
        cash_payable_sgst=cash_s,
        cash_payable_rcm_igst=total_rcm_cash,
        total_cash_payable=total_cash,
        closing_itc_igst=rem_i,
        closing_itc_cgst=rem_c,
        closing_itc_sgst=rem_s,
        table_4a3_rcm_itc=_q(table_4a3_rcm_itc),
        table_4a2_import_services_itc=_q(table_4a2_import_services_itc),
        table_4a5_eligible_itc=_q(table_4a5_eligible_itc),
        table_4b2_itc_reversal=total_4b2,
        table_4b1_sec_17_5_reversal=_q(table_4b1_sec_17_5_reversal),
        table_4d1_ineligible_itc=_q(table_4d1_ineligible),
        opening_itc_igst=open_i,
        opening_itc_cgst=open_c,
        opening_itc_sgst=open_s,
        table_4a1_import_goods_itc=_q(table_4a1_import_goods_itc),
        table_4a4_isd_itc=_q(table_4a4_isd_itc),
        igst_itc_used_for_igst=igst_for_i,
        igst_itc_used_for_cgst=igst_for_c,
        igst_itc_used_for_sgst=igst_for_s,
        cgst_itc_used_for_igst=cgst_for_i,
        cgst_itc_used_for_cgst=cgst_for_c,
        sgst_itc_used_for_igst=sgst_for_i,
        sgst_itc_used_for_sgst=sgst_for_s,
    )


def _outward_kinds_compatible(first: str, second: str) -> bool:
    if first == second:
        return True
    pair = {first, second}
    return pair in {
        frozenset({"b2b", "nil_rated"}),
        frozenset({"b2c", "nil_rated"}),
        frozenset({"cdnr_credit_note", "nil_rated_return"}),
        frozenset({"cdnur_credit_note", "nil_rated_return"}),
    }


def _validate_and_aggregate_supply_lines(
    lines: list[GSPOutwardSupplyLine],
    *,
    aato_inr: Decimal,
    seller_state_prefix: str,
    source_tag: str,
    seen_doc_nos: set[str],
    gstin: str,
    fp: str,
    cancelled_doc_nos: list[str] | None = None,
) -> tuple[
    Decimal,
    Decimal,
    Decimal,
    Decimal,
    Decimal,
    dict[str, Decimal],
    dict[str, Any],
    list[GSPOutwardSupplyLine],
    list[ReconciliationException],
]:
    taxable_net = ZERO
    out_cgst = ZERO
    out_sgst = ZERO
    out_igst = ZERO
    out_cess = ZERO
    category_totals: dict[str, Decimal] = {
        "zero_txval": ZERO,
        "zero_igst": ZERO,
        "zero_cess": ZERO,
        "nil_exempt_txval": ZERO,
        "nongst_txval": ZERO,
    }
    exceptions: list[ReconciliationException] = []
    validated_lines: list[GSPOutwardSupplyLine] = []
    prior_batch_docs = frozenset(seen_doc_nos)
    batch_doc_meta: dict[str, tuple[str, str]] = {}
    batch_doc_kinds: dict[str, set[str]] = {}
    batch_doc_splittable: dict[str, bool] = {}
    batch_doc_line_keys: set[tuple[str, str, str]] = set()
    valid_slab_strs = frozenset(
        {"0", "0.1", "0.25", "1", "1.5", "3", "5", "6", "7.5", "12", "18", "28", "40"}
    )
    hsn_failures: dict[str, dict[str, Any]] = {}
    hsn_failure_order: list[str] = []

    def _record_hsn_failure(raw_code: str, doc_no: str, *, is_b2b: bool) -> None:
        code = raw_code.strip()
        min_digits = 6 if aato_inr > FIVE_CRORE_INR else (4 if is_b2b else 4)
        if code not in hsn_failures:
            hsn_failures[code] = {
                "docs": set(),
                "min_digits": min_digits,
            }
            hsn_failure_order.append(code)
        info = hsn_failures[code]
        info["min_digits"] = max(int(info["min_digits"]), min_digits)
        doc_key = doc_no.strip() or f"blank-{len(info['docs']) + 1}"
        info["docs"].add(doc_key)

    def _hsn_group_text(code: str, documents: int, min_digits: int) -> str:
        singular = documents == 1
        noun = "invoice" if singular else "invoices"
        verb = "has" if singular else "have"
        if not code:
            opening = f"{documents} {noun} {verb} products without a tax code (HSN)."
        elif code.isascii() and code.isdigit() and len(code) < min_digits:
            opening = f"{documents} {noun} {verb} products with the short code {code}."
        else:
            opening = f"{documents} {noun} {verb} products with the wrong code {code}."
        if min_digits >= 6:
            rule = "Brands above Rs 5 crore must show 6 digits."
        else:
            rule = "Every invoice needs a valid HSN code."
        return f"{opening} {rule} Add the codes in To-Do."

    for line in lines:
        kind = line.supply_kind.strip().lower()
        doc_key = line.doc_no.strip().upper()
        doc_meta = (
            line.recipient_gstin.strip().upper(),
            line.place_of_supply.strip(),
        )
        rate_key = ""
        line_splittable = False
        if (
            _is_safe_decimal(line.taxable_value)
            and _is_safe_decimal(line.cgst)
            and _is_safe_decimal(line.sgst)
            and _is_safe_decimal(line.igst)
            and line.taxable_value >= ZERO
            and line.cgst >= ZERO
            and line.sgst >= ZERO
            and line.igst >= ZERO
        ):
            q_tx = _q(line.taxable_value)
            q_c = _q(line.cgst)
            q_s = _q(line.sgst)
            q_i = _q(line.igst)
            rate_key = infer_gst_rate_pct(
                q_tx,
                q_c,
                q_s,
                q_i,
                explicit_rate=line.gst_rate_pct,
            )
            no_mixed_heads = not ((q_c > ZERO or q_s > ZERO) and q_i > ZERO)
            line_splittable = no_mixed_heads and rate_key in valid_slab_strs
        line_sig = (doc_key, line.hsn_code.strip().upper(), rate_key)
        is_duplicate = (
            doc_key in prior_batch_docs
            or (
                doc_key in batch_doc_meta
                and (
                    batch_doc_meta[doc_key] != doc_meta
                    or not batch_doc_splittable.get(doc_key, False)
                    or not line_splittable
                    or any(
                        not _outward_kinds_compatible(existing_kind, kind)
                        for existing_kind in batch_doc_kinds.get(doc_key, set())
                    )
                )
            )
            or line_sig in batch_doc_line_keys
        )
        if is_duplicate:
            exceptions.append(
                ReconciliationException(
                    source=source_tag,
                    code="DUPLICATE_OUTWARD_DOC_NO",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Duplicate outward document number '{line.doc_no}'.",
                )
            )
            continue
        batch_doc_meta.setdefault(doc_key, doc_meta)
        batch_doc_kinds.setdefault(doc_key, set()).add(kind)
        batch_doc_splittable[doc_key] = (
            batch_doc_splittable.get(doc_key, True) and line_splittable
        )
        batch_doc_line_keys.add(line_sig)
        seen_doc_nos.add(doc_key)

        if kind not in VALID_SUPPLY_KINDS:
            exceptions.append(
                ReconciliationException(
                    source=source_tag,
                    code="INVALID_OUTWARD_SUPPLY_KIND",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Line {line.doc_no}: supply_kind '{line.supply_kind}' is not supported."
                    ),
                )
            )
            continue

        if (
            not _is_safe_decimal(line.taxable_value)
            or not _is_safe_decimal(line.cgst)
            or not _is_safe_decimal(line.sgst)
            or not _is_safe_decimal(line.igst)
            or not _is_safe_decimal(line.cess)
            or line.taxable_value < ZERO
            or line.cgst < ZERO
            or line.sgst < ZERO
            or line.igst < ZERO
            or line.cess < ZERO
        ):
            exceptions.append(
                ReconciliationException(
                    source=source_tag,
                    code="INVALID_OUTWARD_TAX_AMOUNT",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Line {line.doc_no} contains negative or unsafe Rupee figures.",
                )
            )
            continue

        is_export_line = kind in {"exp_wp", "exp_wop"}
        cdnur_typ = line.cdnur_typ.strip().upper()
        export_note = (
            kind
            in {
                "cdnur_credit_note",
                "cdnur_debit_note",
                "cdnr_credit_note",
                "cdnr_debit_note",
            }
            and cdnur_typ in {"EXPWP", "EXPWOP"}
        )
        pos = line.place_of_supply.strip()
        if (is_export_line or export_note) and pos in {"", "96"}:
            pos = "96"
        elif pos not in GST_STATE_PREFIX_MAP:
            exceptions.append(
                ReconciliationException(
                    source=source_tag,
                    code="INVALID_PLACE_OF_SUPPLY",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=(
                        f"Line {line.doc_no}: invalid Place of Supply GST state code "
                        f"'{line.place_of_supply}'."
                    ),
                )
            )
            continue

        tx = _q(line.taxable_value)
        c = _q(line.cgst)
        s = _q(line.sgst)
        i = _q(line.igst)
        ce = _q(line.cess)

        if kind in {"exempt", "nil_rated", "nil_rated_return", "non_gst"}:
            if c > ZERO or s > ZERO or i > ZERO or ce > ZERO:
                exceptions.append(
                    ReconciliationException(
                        source=source_tag,
                        code="TAX_ON_EXEMPT_OR_NONGST_SUPPLY",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=_q(c + s + i + ce),
                        narration=(
                            f"Line {line.doc_no}: {kind} supply cannot carry GST/cess "
                            f"(CGST {c}, SGST {s}, IGST {i}, cess {ce})."
                        ),
                    )
                )
                continue
            if not validate_hsn_digits(line.hsn_code, aato_inr, is_b2b=False):
                _record_hsn_failure(line.hsn_code, line.doc_no, is_b2b=False)
                continue
            if kind == "non_gst":
                category_totals["nongst_txval"] = _q(
                    category_totals["nongst_txval"] + tx
                )
            elif kind == "nil_rated_return":
                category_totals["nil_exempt_txval"] = _q(
                    category_totals["nil_exempt_txval"] - tx
                )
            else:
                category_totals["nil_exempt_txval"] = _q(
                    category_totals["nil_exempt_txval"] + tx
                )
            effective = (
                line.model_copy(update={"place_of_supply": pos})
                if pos != line.place_of_supply
                else line
            )
            validated_lines.append(effective)
            continue

        if tx == ZERO and (c > ZERO or s > ZERO or i > ZERO or ce > ZERO):
            exceptions.append(
                ReconciliationException(
                    source=source_tag,
                    code="ZERO_TAXABLE_WITH_POSITIVE_TAX",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=_q(c + s + i + ce),
                    narration=f"Line {line.doc_no}: non-zero GST charged on Rs 0.00 taxable value.",
                )
            )
            continue

        if (c > ZERO or s > ZERO) and i > ZERO:
            exceptions.append(
                ReconciliationException(
                    source=source_tag,
                    code="MIXED_CGST_IGST_TAX_HEADS",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"Line {line.doc_no}: cannot charge both CGST/SGST and IGST on the same line.",
                )
            )
            continue

        if c != s:
            exceptions.append(
                ReconciliationException(
                    source=source_tag,
                    code="UNEQUAL_CGST_SGST",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=abs(_q(c - s)),
                    narration=f"Line {line.doc_no}: CGST (Rs {c}) must equal SGST (Rs {s}).",
                )
            )
            continue

        if is_export_line:
            if c > ZERO or s > ZERO:
                exceptions.append(
                    ReconciliationException(
                        source=source_tag,
                        code="WRONG_PLACE_OF_SUPPLY_TAX_HEAD",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=_q(c + s),
                        narration=(
                            f"Line {line.doc_no}: export supply cannot charge CGST/SGST "
                            "(use zero-rated IGST on WPAY or 0% on WOPAY)."
                        ),
                    )
                )
                continue
            if kind == "exp_wop" and i > ZERO:
                exceptions.append(
                    ReconciliationException(
                        source=source_tag,
                        code="EXPORT_WOP_IGST_FORBIDDEN",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=i,
                        narration=f"Line {line.doc_no}: exp_wop export under LUT cannot charge IGST.",
                    )
                )
                continue
        elif export_note:
            if c > ZERO or s > ZERO:
                exceptions.append(
                    ReconciliationException(
                        source=source_tag,
                        code="WRONG_PLACE_OF_SUPPLY_TAX_HEAD",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=_q(c + s),
                        narration=(
                            f"Line {line.doc_no}: export credit note cannot charge CGST/SGST."
                        ),
                    )
                )
                continue
            if cdnur_typ == "EXPWOP" and i > ZERO:
                exceptions.append(
                    ReconciliationException(
                        source=source_tag,
                        code="EXPORT_WOP_IGST_FORBIDDEN",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=i,
                        narration=(
                            f"Line {line.doc_no}: EXPWOP export note cannot charge IGST."
                        ),
                    )
                )
                continue
        elif seller_state_prefix in GST_STATE_PREFIX_MAP:
            is_intra = pos == seller_state_prefix
            if is_intra and i > ZERO:
                exceptions.append(
                    ReconciliationException(
                        source=source_tag,
                        code="WRONG_PLACE_OF_SUPPLY_TAX_HEAD",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=i,
                        narration=f"Line {line.doc_no}: intra-state POS {pos} cannot charge IGST (use CGST+SGST).",
                    )
                )
                continue
            if not is_intra and (c > ZERO or s > ZERO):
                exceptions.append(
                    ReconciliationException(
                        source=source_tag,
                        code="WRONG_PLACE_OF_SUPPLY_TAX_HEAD",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=_q(c + s),
                        narration=f"Line {line.doc_no}: inter-state POS {pos} cannot charge CGST+SGST (use IGST).",
                    )
                )
                continue

        recipient = line.recipient_gstin.strip().upper()
        registered_kind = kind in {"b2b", "cdnr_credit_note", "cdnr_debit_note"}
        is_b2b = registered_kind and bool(recipient)
        if kind == "b2b" and not recipient:
            exceptions.append(
                ReconciliationException(
                    source=source_tag,
                    code="B2B_MISSING_RECIPIENT_GSTIN",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=f"B2B line {line.doc_no} is missing recipient GSTIN.",
                )
            )
            continue

        if recipient:
            g_chk = validate_gstin(recipient)
            if not g_chk.valid:
                exceptions.append(
                    ReconciliationException(
                        source=source_tag,
                        code="INVALID_OUTWARD_RECIPIENT_GSTIN",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=ZERO,
                        narration=f"Line {line.doc_no} recipient GSTIN invalid: {g_chk.error}",
                    )
                )
                continue

        if not validate_hsn_digits(line.hsn_code, aato_inr, is_b2b=is_b2b):
            _record_hsn_failure(line.hsn_code, line.doc_no, is_b2b=is_b2b)
            continue

        if is_export_line:
            category_totals["zero_txval"] = _q(category_totals["zero_txval"] + tx)
            category_totals["zero_igst"] = _q(category_totals["zero_igst"] + i)
            category_totals["zero_cess"] = _q(category_totals["zero_cess"] + ce)
        elif export_note:
            note_sign = (
                Decimal("-1")
                if kind in {"cdnur_credit_note", "cdnr_credit_note"}
                else Decimal("1")
            )
            category_totals["zero_txval"] = _q(
                category_totals["zero_txval"] + note_sign * tx
            )
            category_totals["zero_igst"] = _q(
                category_totals["zero_igst"] + note_sign * i
            )
            category_totals["zero_cess"] = _q(
                category_totals["zero_cess"] + note_sign * ce
            )
        else:
            sign = (
                Decimal("-1")
                if kind in {"cdnr_credit_note", "cdnur_credit_note"}
                else Decimal("1")
            )
            taxable_net = _q(taxable_net + sign * tx)
            out_cgst = _q(out_cgst + sign * c)
            out_sgst = _q(out_sgst + sign * s)
            out_igst = _q(out_igst + sign * i)
            out_cess = _q(out_cess + sign * ce)

        effective = (
            line.model_copy(update={"place_of_supply": pos})
            if pos != line.place_of_supply
            else line
        )
        validated_lines.append(effective)

    for hsn_code in hsn_failure_order:
        info = hsn_failures[hsn_code]
        documents = len(info["docs"])
        min_digits = int(info["min_digits"])
        exceptions.append(
            ReconciliationException(
                source=source_tag,
                code="TABLE12_OUTWARD_HSN_INVALID",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=_hsn_group_text(hsn_code, documents, min_digits),
                metadata={
                    "hsn_code": hsn_code,
                    "documents": documents,
                    "min_digits": min_digits,
                },
            )
        )

    gstr1_payload = build_gstn_gstr1_payload(
        gstin=gstin,
        fp=fp,
        lines=validated_lines,
        seller_state_prefix=seller_state_prefix,
        cancelled_doc_nos=cancelled_doc_nos,
    )

    return (
        taxable_net,
        out_cgst,
        out_sgst,
        out_igst,
        out_cess,
        category_totals,
        gstr1_payload,
        validated_lines,
        exceptions,
    )


def prepare_gsp_filing_bundle(request: GSPFilingPrepareRequest) -> GSPFilingPrepareResult:
    """Build deterministic GSTR-1, GSTR-1A, IMS->2B & GSTR-3B GSP payloads with Rule 26/88A/88D."""
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    gstin = request.taxpayer_gstin.strip().upper()
    g_chk = validate_gstin(gstin)
    if not g_chk.valid:
        exceptions.append(
            ReconciliationException(
                source="gsp_bridge",
                code="INVALID_TAXPAYER_GSTIN",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=f"Invalid taxpayer GSTIN '{request.taxpayer_gstin}': {g_chk.error}",
            )
        )

    rp_ok, rp_code, rp_msg = validate_return_period(request.return_period, request.as_of_date)
    if not rp_ok and rp_code and rp_msg:
        exceptions.append(
            ReconciliationException(
                source="gsp_bridge",
                code=rp_code,
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=rp_msg,
            )
        )

    if not _is_safe_decimal(request.aato_inr) or request.aato_inr < ZERO:
        exceptions.append(
            ReconciliationException(
                source="gsp_bridge",
                code="INVALID_AATO",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration="Annual turnover (AATO) must be >= Rs 0.00.",
            )
        )

    req_rcm_i = max(ZERO, _q(request.rcm_igst))
    req_rcm_c = max(ZERO, _q(request.rcm_cgst))
    req_rcm_s = max(ZERO, _q(request.rcm_sgst))
    req_rcm_tax_total = _q(req_rcm_i + req_rcm_c + req_rcm_s)
    raw_rcm_tx = _q(request.rcm_taxable_value)
    raw_rcm_import_i = (
        _q(request.rcm_import_services_igst)
        if _is_safe_decimal(request.rcm_import_services_igst)
        else ZERO
    )
    if (
        not _is_safe_decimal(request.rcm_import_services_igst)
        or raw_rcm_import_i < ZERO
        or raw_rcm_import_i > req_rcm_i
    ):
        exceptions.append(
            ReconciliationException(
                source="gsp_bridge",
                code="RCM_IMPORT_SERVICES_EXCEEDS_RCM_IGST",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=abs(raw_rcm_import_i),
                narration=(
                    f"GST on imported services (Rs {raw_rcm_import_i}) cannot be more than "
                    f"the reverse-charge IGST on the return (Rs {req_rcm_i})."
                ),
            )
        )
    if (
        not _is_safe_decimal(request.rcm_taxable_value)
        or not _is_safe_decimal(request.rcm_igst)
        or not _is_safe_decimal(request.rcm_cgst)
        or not _is_safe_decimal(request.rcm_sgst)
        or request.rcm_taxable_value < ZERO
        or request.rcm_igst < ZERO
        or request.rcm_cgst < ZERO
        or request.rcm_sgst < ZERO
        or request.rcm_cgst != request.rcm_sgst
        or (raw_rcm_tx > ZERO and req_rcm_tax_total == ZERO)
        or (raw_rcm_tx == ZERO and req_rcm_tax_total > ZERO)
    ):
        exceptions.append(
            ReconciliationException(
                source="gsp_bridge",
                code="INVALID_RCM_FIGURES",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    "RCM taxable value and RCM tax (IGST or equal CGST/SGST) must either both "
                    "be Rs 0.00 or both be > Rs 0.00."
                ),
            )
        )

    # 1. Recompute IMS -> GSTR-2B
    ims_res = recompute_ims_to_gstr2b(
        IMSRecomputeRequest(
            recipient_gstin=gstin,
            return_period=request.return_period,
            as_of_date=request.as_of_date,
            records=request.ims_records,
        )
    )
    for ex in ims_res.exceptions:
        if ex.code not in {"INVALID_RECIPIENT_GSTIN", rp_code or ""}:
            exceptions.append(ex)
    warnings.extend(ims_res.warnings)

    # 2. Outward supplies (GSTR-1) with expanded GSTN supply kinds
    seller_prefix = gstin[:2] if g_chk.valid else ""
    seen_doc_nos: set[str] = set()
    (
        tx_1,
        c_1,
        s_1,
        i_1,
        cess_1,
        cats_1,
        gstr1_payload,
        validated_outward,
        g1_exs,
    ) = _validate_and_aggregate_supply_lines(
        request.outward_lines,
        aato_inr=request.aato_inr,
        seller_state_prefix=seller_prefix,
        source_tag="gstr1",
        seen_doc_nos=seen_doc_nos,
        gstin=gstin,
        fp=request.return_period.strip(),
        cancelled_doc_nos=request.cancelled_doc_nos,
    )
    exceptions.extend(g1_exs)

    # 3. Single-use Form GSTR-1A handling (July 2025+ hard-locked GSTR-3B Table 3.1)
    gstr1a_required = False
    gstr1a_payload: dict[str, Any] | None = None
    tx_1a = ZERO
    c_1a = ZERO
    s_1a = ZERO
    i_1a = ZERO
    cess_1a = ZERO
    cats_1a: dict[str, Decimal] = {
        "zero_txval": ZERO,
        "zero_igst": ZERO,
        "zero_cess": ZERO,
        "nil_exempt_txval": ZERO,
        "nongst_txval": ZERO,
    }
    validated_late: list[GSPOutwardSupplyLine] = []
    unfiled_late_warning = False

    if request.late_adjustments:
        if request.gstr3b_already_filed:
            msg = (
                "GSTR-1A Blocked: Form GSTR-3B for this tax period is already filed. "
                "Report late amendments in next month's GSTR-1/1A."
            )
            exceptions.append(
                ReconciliationException(
                    source="gsp_bridge",
                    code="GSTR1A_BLOCKED_AFTER_3B_FILED",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )
        elif request.gstr1a_already_filed:
            msg = (
                "GSTR-1A Single-Use Limit Reached: Form GSTR-1A can only be filed ONCE per tax period "
                "between GSTR-1 and GSTR-3B."
            )
            exceptions.append(
                ReconciliationException(
                    source="gsp_bridge",
                    code="GSTR1A_ALREADY_FILED_ONCE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )
        elif request.gstr1_already_filed:
            (
                tx_1a,
                c_1a,
                s_1a,
                i_1a,
                cess_1a,
                cats_1a,
                g1a_base_payload,
                validated_late,
                g1a_exs,
            ) = _validate_and_aggregate_supply_lines(
                request.late_adjustments,
                aato_inr=request.aato_inr,
                seller_state_prefix=seller_prefix,
                source_tag="gstr1a",
                seen_doc_nos=seen_doc_nos,
                gstin=gstin,
                fp=request.return_period.strip(),
            )
            exceptions.extend(g1a_exs)
            gstr1a_required = True
            gstr1a_payload = {
                **g1a_base_payload,
                "amendment_window": "POST_GSTR1_PRE_GSTR3B",
            }
            msg = (
                f"Form GSTR-1A Amendment Prepared: GSTR-1 is already filed, so {len(request.late_adjustments)} "
                f"late invoice(s) (IGST Rs {i_1a}, CGST Rs {c_1a}, SGST Rs {s_1a}) auto-populate into "
                "hard-locked GSTR-3B Table 3.1 via single-use GSTR-1A."
            )
            warnings.append(msg)
        else:
            unfiled_late_warning = True
            msg = (
                "GSTR-1 is not filed yet — include late adjustments directly inside outward_lines before filing GSTR-1 "
                "(Form GSTR-1A only opens after GSTR-1 is filed)."
            )
            warnings.append(msg)
            exceptions.append(
                ReconciliationException(
                    source="gsp_bridge",
                    code="LATE_ADJUSTMENTS_BEFORE_GSTR1_FILED",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ZERO,
                    narration=msg,
                )
            )

    net_out_tx = _q(tx_1 + tx_1a)
    net_out_c = _q(c_1 + c_1a)
    net_out_s = _q(s_1 + s_1a)
    net_out_i = _q(i_1 + i_1a)
    net_out_cess = _q(cess_1 + cess_1a)
    negative_liability_igst = max(ZERO, _q(-net_out_i))
    negative_liability_cgst = max(ZERO, _q(-net_out_c))
    negative_liability_sgst = max(ZERO, _q(-net_out_s))

    export_zero_txval = _q(
        cats_1["zero_txval"]
        + cats_1a["zero_txval"]
        + max(ZERO, _q(request.export_zero_rated_taxable))
    )
    export_zero_igst = _q(
        cats_1["zero_igst"]
        + cats_1a["zero_igst"]
        + max(ZERO, _q(request.export_zero_rated_igst))
    )
    export_zero_cess = _q(cats_1["zero_cess"] + cats_1a["zero_cess"])
    nil_exempt_txval = _q(
        cats_1["nil_exempt_txval"]
        + cats_1a["nil_exempt_txval"]
        + max(ZERO, _q(request.nil_exempt_taxable))
    )
    nongst_txval = _q(
        cats_1["nongst_txval"]
        + cats_1a["nongst_txval"]
        + max(ZERO, _q(request.non_gst_taxable))
    )

    rcm_tx = max(ZERO, raw_rcm_tx)
    rcm_i = max(ZERO, _q(req_rcm_i + ims_res.ims_rcm_igst))
    rcm_c = max(ZERO, _q(req_rcm_c + ims_res.ims_rcm_cgst))
    rcm_s = max(ZERO, _q(req_rcm_s + ims_res.ims_rcm_sgst))
    total_rcm_tax = _q(rcm_i + rcm_c + rcm_s)
    import_services_igst = min(max(ZERO, raw_rcm_import_i), rcm_i)
    domestic_rcm_igst = _q(rcm_i - import_services_igst)

    # Rule 67A strict Nil Return check: ZERO outward/exports/exempt/non-GST/RCM/ITC/4B/4D activity
    is_nil_return = (
        len(request.outward_lines) == 0
        and len(request.late_adjustments) == 0
        and rcm_tx == ZERO
        and total_rcm_tax == ZERO
        and req_rcm_c == ZERO
        and req_rcm_s == ZERO
        and export_zero_txval == ZERO
        and export_zero_igst == ZERO
        and export_zero_cess == ZERO
        and nil_exempt_txval == ZERO
        and nongst_txval == ZERO
        and max(ZERO, _q(request.import_goods_itc_igst)) == ZERO
        and max(ZERO, _q(request.import_goods_itc_cess)) == ZERO
        and max(ZERO, _q(request.isd_itc_igst)) == ZERO
        and max(ZERO, _q(request.isd_itc_cgst)) == ZERO
        and max(ZERO, _q(request.isd_itc_sgst)) == ZERO
        and max(ZERO, _q(request.direct_gstr2b_itc_igst)) == ZERO
        and max(ZERO, _q(request.direct_gstr2b_itc_cgst)) == ZERO
        and max(ZERO, _q(request.direct_gstr2b_itc_sgst)) == ZERO
        and max(ZERO, _q(request.direct_gstr2b_rev_igst)) == ZERO
        and max(ZERO, _q(request.direct_gstr2b_rev_cgst)) == ZERO
        and max(ZERO, _q(request.direct_gstr2b_rev_sgst)) == ZERO
        and max(ZERO, _q(request.direct_gstr2b_inelig_igst)) == ZERO
        and max(ZERO, _q(request.direct_gstr2b_inelig_cgst)) == ZERO
        and max(ZERO, _q(request.direct_gstr2b_inelig_sgst)) == ZERO
        and ims_res.recomputed_2b_net_itc == ZERO
        and ims_res.table_4b2_itc_reversal == ZERO
        and ims_res.table_4d1_ineligible_itc == ZERO
        and ims_res.held_pending_itc == ZERO
        and ims_res.no_action_risk_count == 0
    )

    # 4. Rule 26(1) DSC vs EVC routing
    auth_res, auth_exs = evaluate_rule26_auth_routing(
        request.entity_type,
        request.auth_mode,
        is_nil_return=is_nil_return,
    )
    exceptions.extend(auth_exs)

    imp_i = max(ZERO, _q(request.import_goods_itc_igst))
    imp_cess = max(ZERO, _q(request.import_goods_itc_cess))
    isd_i = max(ZERO, _q(request.isd_itc_igst))
    isd_c = max(ZERO, _q(request.isd_itc_cgst))
    isd_s = max(ZERO, _q(request.isd_itc_sgst))
    dir_i = max(ZERO, _q(request.direct_gstr2b_itc_igst))
    dir_c = max(ZERO, _q(request.direct_gstr2b_itc_cgst))
    dir_s = max(ZERO, _q(request.direct_gstr2b_itc_sgst))
    rev_dir_i = max(ZERO, _q(request.direct_gstr2b_rev_igst))
    rev_dir_c = max(ZERO, _q(request.direct_gstr2b_rev_cgst))
    rev_dir_s = max(ZERO, _q(request.direct_gstr2b_rev_sgst))
    inelig_dir_i = max(ZERO, _q(request.direct_gstr2b_inelig_igst))
    inelig_dir_c = max(ZERO, _q(request.direct_gstr2b_inelig_cgst))
    inelig_dir_s = max(ZERO, _q(request.direct_gstr2b_inelig_sgst))

    total_4a5_i = _q(ims_res.recomputed_2b_igst + dir_i)
    total_4a5_c = _q(ims_res.recomputed_2b_cgst + dir_c)
    total_4a5_s = _q(ims_res.recomputed_2b_sgst + dir_s)
    total_4b2_i = _q(ims_res.table_4b2_igst_reversal + rev_dir_i)
    total_4b2_c = _q(ims_res.table_4b2_cgst_reversal + rev_dir_c)
    total_4b2_s = _q(ims_res.table_4b2_sgst_reversal + rev_dir_s)
    # CBIC Circular 170/02/2022: Sec 17(5) blocked ITC is included in 4(A)(5) gross and
    # reversed in 4(B)(1) (RUL), keeping 4(C) net ITC and net tax payable 100% identical.
    total_4b1_i = _q(ims_res.table_4b1_igst_reversal + inelig_dir_i)
    total_4b1_c = _q(ims_res.table_4b1_cgst_reversal + inelig_dir_c)
    total_4b1_s = _q(ims_res.table_4b1_sgst_reversal + inelig_dir_s)
    total_4b1 = _q(total_4b1_i + total_4b1_c + total_4b1_s)
    gross_4a5_i = _q(total_4a5_i + total_4b1_i)
    gross_4a5_c = _q(total_4a5_c + total_4b1_c)
    gross_4a5_s = _q(total_4a5_s + total_4b1_s)

    # 5. Rule 88D (DRC-01C) Excess ITC Over GSTR-2B Check (all Table 4(A) heads respected)
    net_igst_itc_cap = max(
        ZERO,
        _q(total_4a5_i + rcm_i + imp_i + isd_i - total_4b2_i),
    )
    net_cgst_itc_cap = max(
        ZERO,
        _q(total_4a5_c + rcm_c + isd_c - total_4b2_c),
    )
    net_sgst_itc_cap = max(
        ZERO,
        _q(total_4a5_s + rcm_s + isd_s - total_4b2_s),
    )
    max_legal_itc = _q(
        net_igst_itc_cap + net_cgst_itc_cap + net_sgst_itc_cap + imp_cess
    )
    rule_88d_ok = True
    if request.claimed_itc_override is not None:
        if not _is_safe_decimal(request.claimed_itc_override) or request.claimed_itc_override < ZERO:
            rule_88d_ok = False
            exceptions.append(
                ReconciliationException(
                    source="gsp_bridge",
                    code="INVALID_CLAIMED_ITC_OVERRIDE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=ZERO,
                    narration="Claimed ITC override must be >= Rs 0.00.",
                )
            )
        elif _q(request.claimed_itc_override) > max_legal_itc:
            excess = _q(request.claimed_itc_override - max_legal_itc)
            rule_88d_ok = False
            msg = (
                f"Blocked under CGST Rule 88D (DRC-01C Risk): Claimed ITC Rs {_q(request.claimed_itc_override)} "
                f"exceeds IMS-recomputed GSTR-2B + Cash RCM limit (Rs {max_legal_itc}) by Rs {excess}."
            )
            exceptions.append(
                ReconciliationException(
                    source="gsp_bridge",
                    code="RULE_88D_EXCESS_ITC_OVER_2B",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=excess,
                    narration=msg,
                )
            )

    # 6. Rule 88A / Sec 49(5) IGST-first utilization + Sec 49(4) mandatory Cash RCM
    total_itc_i = _q(total_4a5_i + rcm_i + imp_i + isd_i)
    total_itc_c = _q(total_4a5_c + rcm_c + isd_c)
    total_itc_s = _q(total_4a5_s + rcm_s + isd_s)
    domestic_output_igst = max(ZERO, _q(net_out_i))
    export_output_igst = max(ZERO, _q(export_zero_igst))
    util = compute_gstr3b_utilization(
        output_igst=_q(domestic_output_igst + export_output_igst),
        output_cgst=max(ZERO, net_out_c),
        output_sgst=max(ZERO, net_out_s),
        rcm_igst=rcm_i,
        rcm_cgst=rcm_c,
        rcm_sgst=rcm_s,
        itc_igst=total_itc_i,
        itc_cgst=total_itc_c,
        itc_sgst=total_itc_s,
        table_4a3_rcm_itc=_q(total_rcm_tax - import_services_igst),
        table_4a2_import_services_itc=import_services_igst,
        table_4a5_eligible_itc=_q(total_4a5_i + total_4a5_c + total_4a5_s),
        table_4b2_reversal=_q(total_4b2_i + total_4b2_c + total_4b2_s),
        table_4b2_igst_reversal=total_4b2_i,
        table_4b2_cgst_reversal=total_4b2_c,
        table_4b2_sgst_reversal=total_4b2_s,
        table_4b1_sec_17_5_reversal=total_4b1,
        table_4d1_ineligible=_q(
            ims_res.table_4d1_ineligible_itc + inelig_dir_i + inelig_dir_c + inelig_dir_s
        ),
        opening_itc_igst=max(ZERO, _q(request.opening_itc_igst)),
        opening_itc_cgst=max(ZERO, _q(request.opening_itc_cgst)),
        opening_itc_sgst=max(ZERO, _q(request.opening_itc_sgst)),
        table_4a1_import_goods_itc=imp_i,
        table_4a4_isd_itc=_q(isd_i + isd_c + isd_s),
    )

    combined_lines = list(validated_outward) + list(validated_late)
    inter_sup = compute_table_3_2_inter_sup(combined_lines, seller_prefix)
    inter_sup_negative_txval = Decimal(
        str(inter_sup.get("negative_txval", "0.00"))
    )
    inter_sup_negative_iamt = Decimal(
        str(inter_sup.get("negative_iamt", "0.00"))
    )

    gstr3b_payload = build_gstn_gstr3b_payload(
        gstin=gstin,
        ret_period=request.return_period.strip(),
        utilization=util,
        osup_det_txval=net_out_tx,
        osup_det_igst=net_out_i,
        osup_det_cgst=net_out_c,
        osup_det_sgst=net_out_s,
        osup_det_cess=net_out_cess,
        osup_zero_txval=export_zero_txval,
        osup_zero_igst=export_zero_igst,
        osup_zero_cess=export_zero_cess,
        osup_nil_exmp_txval=nil_exempt_txval,
        isup_rev_txval=rcm_tx,
        isup_rev_igst=rcm_i,
        isup_rev_cgst=rcm_c,
        isup_rev_sgst=rcm_s,
        isup_rev_cess=ZERO,
        osup_nongst_txval=max(ZERO, nongst_txval),
        inter_sup=inter_sup,
        itc_4a1_impg=GSTR2BTaxHeads(igst=imp_i, cess=imp_cess),
        itc_4a2_imps=GSTR2BTaxHeads(igst=import_services_igst),
        itc_4a3_isrc=GSTR2BTaxHeads(
            igst=domestic_rcm_igst, cgst=rcm_c, sgst=rcm_s
        ),
        itc_4a4_isd=GSTR2BTaxHeads(igst=isd_i, cgst=isd_c, sgst=isd_s),
        itc_4a5_oth=GSTR2BTaxHeads(
            igst=gross_4a5_i, cgst=gross_4a5_c, sgst=gross_4a5_s
        ),
        itc_4b1_rul=GSTR2BTaxHeads(
            igst=total_4b1_i, cgst=total_4b1_c, sgst=total_4b1_s
        ),
        itc_4b2_oth=GSTR2BTaxHeads(
            igst=total_4b2_i, cgst=total_4b2_c, sgst=total_4b2_s
        ),
        itc_4d1_rul=GSTR2BTaxHeads(),
        itc_4d2_oth=GSTR2BTaxHeads(),
    )

    has_hard = any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exceptions)
    has_review = (
        bool(exceptions)
        or ims_res.no_action_risk_count > 0
        or gstr1a_required
        or unfiled_late_warning
    )
    month_label = month_year_label(request.return_period.strip())
    if has_hard:
        state = SafeEndState.HARD_INTEGRITY_BLOCK
        summary = (
            f"Filing check blocked for {month_label}: fix "
            f"{sum(1 for e in exceptions if e.severity == SafeEndState.HARD_INTEGRITY_BLOCK)} "
            "GST rule error(s) before these files can be used."
        )
    elif has_review:
        state = SafeEndState.NEEDS_REVIEW
        summary = (
            f"Your {month_label} GST return needs your check before you file. "
            f"Cash to pay: Rs {format(util.total_cash_payable, ',.2f')} "
            f"(includes Rs {format(util.cash_payable_rcm_igst, ',.2f')} you pay yourself under reverse charge)."
        )
        if ims_res.no_action_risk_count > 0:
            summary += (
                f" {ims_res.no_action_risk_count} bill(s) in your GST credit file are not in "
                "your books yet. Check them before filing."
            )
        else:
            summary += " Review the notes below before you file."
    else:
        state = SafeEndState.AUTO_VERIFIED
        credit_used = _q(
            util.itc_used_on_igst + util.itc_used_on_cgst + util.itc_used_on_sgst
        )
        summary = (
            f"Your {month_label} return is ready. "
            f"You pay Rs {format(util.total_cash_payable, ',.2f')}. "
            f"Credit used: Rs {format(credit_used, ',.2f')}."
        )
        if util.cash_payable_rcm_igst > ZERO:
            summary += (
                " GST you pay yourself and claim back: "
                f"Rs {format(util.cash_payable_rcm_igst, ',.2f')}."
            )

    return GSPFilingPrepareResult(
        safe_end_state=state,
        taxpayer_gstin=gstin,
        return_period=request.return_period.strip(),
        is_nil_return=is_nil_return,
        gstr1_already_filed=request.gstr1_already_filed,
        gstr3b_already_filed=request.gstr3b_already_filed,
        auth_routing=auth_res,
        ims_summary=ims_res,
        gstr1_payload=gstr1_payload,
        gstr1a_required=gstr1a_required,
        gstr1a_payload=gstr1a_payload,
        gstr3b_payload=gstr3b_payload,
        gstr3b_utilization=util,
        table_4b1_sec_17_5_reversal=total_4b1,
        gstr3b_table3_1_hard_locked=True,
        rule_88d_compliant=rule_88d_ok,
        gsp_compliance_note=GSP_COMPLIANCE_NOTE,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
        negative_liability_igst=_q(negative_liability_igst),
        negative_liability_cgst=_q(negative_liability_cgst),
        negative_liability_sgst=_q(negative_liability_sgst),
        inter_sup_negative_txval=_q(inter_sup_negative_txval),
        inter_sup_negative_iamt=_q(inter_sup_negative_iamt),
    )
