"""Deterministic Founder-First Inbox Aggregator.

Pure symbolic Decimal engine (zero AI/HTTP imports, zero float() or float literals).
Translates saved SQLite books, pending bills, COD/weight disputes, GSTR-2B nudges,
and statutory calendars into a calm, jargon-free To-Do list with technical tax
codes tucked strictly into `ca_technical_details`.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from src.engine.compliance_schemes import (
    build_compliance_calendar,
    extract_workspace_signals,
)
from src.engine.gst import _q
from src.engine.purchase_bills import BLOCKED_SAC_CODES
from src.schema import (
    ComplianceProfileRequest,
    DeadlineCategory,
    DeadlineUrgency,
    EntityType,
    FounderInboxCategory,
    FounderInboxItem,
    FounderInboxResponse,
    FounderInboxUrgency,
    FounderMonthlySnapshot,
    PurchaseBillDraft,
    PurchaseBillResult,
    PurchaseBillSource,
    ReverseChargeKind,
    SafeEndState,
    StoredPurchaseBill,
    WorkspaceStateResponse,
    default_today_ist,
)

ZERO = Decimal("0.00")
ONE = Decimal("1.00")


def _bill_fields(draft: PurchaseBillDraft) -> dict[str, object]:
    return {
        "vendor_name": draft.vendor_name,
        "vendor_gstin": draft.vendor_gstin,
        "invoice_no": draft.invoice_no,
        "invoice_date": draft.invoice_date.isoformat() if draft.invoice_date else "",
        "place_of_supply": draft.place_of_supply,
        "hsn_or_sac": draft.hsn_or_sac,
        "description": draft.description,
        "currency": draft.currency,
        "usd_amount": str(_q(draft.usd_amount)),
        "fx_rate": str(_q(draft.fx_rate)),
        "taxable_value": str(_q(draft.taxable_value)),
        "cgst": str(_q(draft.cgst)),
        "sgst": str(_q(draft.sgst)),
        "igst": str(_q(draft.igst)),
        "other_charges": str(_q(draft.other_charges)),
        "round_off": str(_q(draft.round_off)),
        "total_amount": str(_q(draft.total_amount)),
        "founder_category": (
            draft.founder_category.value if draft.founder_category is not None else ""
        ),
        "rcm_choice": (
            draft.rcm_choice.value if draft.rcm_choice is not None else ""
        ),
        "claim_credit": draft.claim_credit,
        "buyer_gstin_on_bill": draft.buyer_gstin_on_bill,
    }


def _bill_problems(result: PurchaseBillResult) -> list[dict[str, str]]:
    problems: list[dict[str, str]] = []
    seen_texts: set[str] = set()
    for exc in result.exceptions:
        if exc.narration in seen_texts:
            continue
        seen_texts.add(exc.narration)
        problems.append({"code": exc.code, "text": exc.narration})
    return problems


def _bill_arithmetic_gap(stored: StoredPurchaseBill) -> tuple[Decimal, Decimal]:
    draft = stored.draft
    taxable = _q(draft.taxable_value)
    other = _q(draft.other_charges)
    round_off = _q(draft.round_off)
    total = _q(draft.total_amount)
    printed_tax = _q(_q(draft.cgst) + _q(draft.sgst) + _q(draft.igst))
    base_without_gst = _q(taxable + other + round_off)
    if (
        base_without_gst > ZERO
        and abs(_q(total - base_without_gst)) <= ONE
    ):
        gst_charged = ZERO
    else:
        gst_charged = printed_tax
    gst_in_total = gst_charged if stored.result.is_rcm else printed_tax
    total_excl = _q(taxable + gst_in_total + other)
    return _q(total - total_excl), other


def _bill_choices(stored: StoredPurchaseBill) -> list[dict[str, object]]:
    result = stored.result
    draft = stored.draft
    codes = {e.code for e in result.exceptions}
    if result.sec_17_5_blocked or "SEC_17_5_BLOCKED_CREDIT" in codes:
        choices: list[dict[str, object]] = [
            {"label": "Save as normal expense", "body": {"founder_approved": True}}
        ]
        clean_sac = re.sub(
            r"[^0-9]", "", result.hsn_or_sac or draft.hsn_or_sac or ""
        )
        if clean_sac not in BLOCKED_SAC_CODES:
            choices.append(
                {
                    "label": "This is stock or a business cost",
                    "body": {
                        "founder_approved": True,
                        "founder_category": "inventory_goods",
                    },
                }
            )
        return choices
    if codes & {"REVERSE_CHARGE_CHECK", "REVERSE_CHARGE_ANSWER_NEEDED"}:
        kind_value = result.rcm_kind.value
        if kind_value == ReverseChargeKind.NONE.value and draft.rcm_choice is not None:
            kind_value = draft.rcm_choice.value
        return [
            {
                "label": "Yes, I pay the GST myself",
                "body": {
                    "founder_approved": True,
                    "rcm_choice": kind_value,
                },
            },
            {
                "label": "No reverse charge on this bill",
                "body": {"founder_approved": True, "rcm_choice": "none"},
            },
        ]
    if codes & {"OTHER_STATE_CGST_SGST_INELIGIBLE", "ITC_TIME_BARRED"}:
        return [
            {
                "label": "Save without GST credit",
                "body": {"founder_approved": True},
            }
        ]
    if "BUYER_GSTIN_MISSING" in codes:
        return [
            {
                "label": "Save without GST credit",
                "body": {"founder_approved": True},
            },
            {
                "label": "My GST number is on the bill",
                "body": {"founder_approved": True, "buyer_gstin_on_bill": True},
            },
        ]
    if codes & {"GST_CHARGED_WITHOUT_VENDOR_GSTIN", "INVALID_VENDOR_GSTIN"}:
        return [
            {
                "label": "Save without GST credit",
                "body": {"founder_approved": True, "claim_credit": False},
            }
        ]
    if "BILL_ARITHMETIC_MISMATCH" in codes:
        gap, existing_other = _bill_arithmetic_gap(stored)
        if gap > ZERO:
            return [
                {
                    "label": f"The extra ₹{gap} has no GST",
                    "body": {
                        "founder_approved": True,
                        "other_charges": str(_q(existing_other + gap)),
                    },
                }
            ]
    if "FUTURE_INVOICE_DATE" in codes:
        return []
    return [{"label": "Approve & save", "body": {"founder_approved": True}}]


_SALES_PROBLEM_TITLES: dict[str, str] = {
    "MISSING_BUYER_STATE": "Order {ref} is missing the buyer's state",
    "NON_INR_ORDER": "Order {ref} is in a foreign currency",
    "INVALID_ORDER_AMOUNTS": "Order {ref} has broken totals",
    "ORDER_MATH_DRIFT": "Order {ref} totals do not add up",
    "TAX_RATE_MISMATCH": "Order {ref} GST rate needs a check",
    "ZERO_TAX_ON_TAXABLE_GOODS": "Order {ref} charged 0% GST on taxable goods",
    "PARTIAL_COD_SPLIT_UNKNOWN": "Partial-COD order {ref} has no shipment record",
    "INVALID_PARTIAL_COD_SPLIT": "Partial-COD split is invalid on order {ref}",
    "PREPAID_UNSETTLED": "Order {ref} payment not yet matched in Razorpay",
    "UNMATCHED_RAZORPAY_SETTLEMENT": "Razorpay payment {ref} has no matching order",
    "UNMATCHED_SHIPROCKET_SHIPMENT": "Courier shipment {ref} has no matching order",
    "COD_REMITTANCE_PENDING": "Order {ref} COD cash not yet paid out",
    "COD_MISSING_UTR": "Order {ref} COD payout is missing its bank UTR",
    "COD_SHORT_REMITTANCE": "Order {ref} COD payout is short",
    "COD_OVER_REMITTANCE": "Order {ref} COD payout is higher than expected",
    "SHIPROCKET_WEIGHT_DISCREPANCY": "Courier overcharged for parcel weight on {ref}",
    "ORDER_MISSING_SHIPMENT": "Order {ref} has no courier shipment record",
    "CANCELLED_ORDER_HAS_SETTLEMENT": "Cancelled order {ref} still has a payment",
    "CANCELLED_ORDER_HAS_COURIER_CHARGES": "Cancelled order {ref} still has courier charges",
}

_SALES_MONEY_COVERED_CODES = frozenset(
    {"COD_REMITTANCE_PENDING", "SHIPROCKET_WEIGHT_DISCREPANCY"}
)


def _sales_exception_order_refs(metadata: dict[str, object]) -> list[str]:
    order_ref = str(metadata.get("order_id") or "").strip()
    if order_ref:
        return [order_ref]
    awb = str(metadata.get("awb") or "").strip()
    if awb:
        return [awb]
    entity_id = str(metadata.get("entity_id") or "").strip()
    if entity_id:
        return [entity_id]
    candidates = metadata.get("candidate_order_ids")
    if isinstance(candidates, list):
        clean = [str(item).strip() for item in candidates if str(item).strip()]
        if clean:
            return clean
    return []


def _sales_exception_title(exc_code: str, order_ref: str) -> str:
    template = _SALES_PROBLEM_TITLES.get(exc_code)
    if template:
        return template.format(ref=order_ref or "on your sales file")
    readable = exc_code.replace("_", " ").strip().lower()
    if order_ref:
        return f"Check {readable} on order {order_ref}"
    return f"Check sales problem: {readable}"


def _fmt_inr(amount: Decimal) -> str:
    """Format Decimal as exact Indian comma-grouped Rupee string without floats."""
    q = _q(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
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
    suffix = "" if frac_part == "00" else f".{frac_part}"
    return f"{sign}₹{grouped}{suffix}"


def build_founder_inbox(
    ws: WorkspaceStateResponse, *, as_of: date | None = None
) -> FounderInboxResponse:
    """Build a calm, plain-English action inbox & monthly snapshot from SQLite state."""
    needs_onboarding = (
        not ws.is_sample_company
        and not ws.brand_profile.brand_name.strip()
        and not ws.brand_profile.brand_gstin.strip()
    )

    items: list[FounderInboxItem] = []

    # 1. Pending purchase bills -> plain-English approvals or quick field fixes
    for stored in ws.pending_bills:
        res = stored.result
        draft = stored.draft
        vendor = res.vendor_name.strip() or stored.bill_id
        tax_sum = _q(res.cgst + res.sgst + res.igst)
        common_bill_meta = {
            "source": draft.source.value,
            "filename": draft.filename,
            "has_document": stored.has_document,
            "vendor_gstin": draft.vendor_gstin,
            "total_amount": str(_q(res.total_amount)),
            "taxable_value": str(_q(res.taxable_value)),
            "invoice_date": draft.invoice_date.isoformat() if draft.invoice_date else "",
            "extractor_mode": draft.extractor_mode,
            "safe_end_state": res.safe_end_state.value,
            "raw_excerpt": draft.raw_excerpt,
        }
        payload_extras: dict[str, object] = {
            "bill_fields": _bill_fields(draft),
            "problems": _bill_problems(res),
            "choices": _bill_choices(stored),
        }

        if res.sec_17_5_blocked:
            items.append(
                FounderInboxItem(
                    id=f"bill-{stored.bill_id}",
                    category=FounderInboxCategory.APPROVAL,
                    urgency=FounderInboxUrgency.NORMAL,
                    title=f"Save {vendor} as a normal expense",
                    plain_reason=(
                        "GST cannot be claimed on team meals or restaurant food. "
                        "Tap below to record the full bill safely in your expenses."
                    ),
                    rupee_impact=_q(res.total_amount),
                    rupee_impact_label=f"{_fmt_inr(res.total_amount)} expense",
                    action_kind="acknowledge_blocked",
                    action_label="Save as normal expense",
                    action_payload={
                        **common_bill_meta,
                        "bill_id": stored.bill_id,
                        "vendor_name": vendor,
                        "invoice_no": draft.invoice_no,
                        **payload_extras,
                    },
                    ca_technical_details=(
                        f"Bill {stored.bill_id} ({draft.invoice_no or 'No Inv'}): "
                        f"Blocked under CGST Section 17(5)(b); {_fmt_inr(res.blocked_itc)} tax "
                        "routed to GSTR-3B Table 4(D)(1) and expensed in P&L."
                    ),
                )
            )
            continue

        is_foreign_rcm = res.is_rcm and res.rcm_kind in {
            ReverseChargeKind.IMPORT_OF_SERVICES,
            ReverseChargeKind.NONE,
        }
        if is_foreign_rcm:
            rcm_tax = _q(res.rcm_igst_payable)
            fx_q = _q(draft.fx_rate)
            inv_date_lbl = draft.invoice_date.strftime("%d %b %Y") if draft.invoice_date else ""
            fx_date_lbl = (
                draft.fx_rate_date.strftime("%d %b %Y")
                if draft.fx_rate_date
                else inv_date_lbl
            )
            if draft.fx_rate_source:
                on_date = f" on {inv_date_lbl}" if inv_date_lbl else ""
                plain_reason = (
                    f"Foreign software bill (${draft.usd_amount}{on_date}). "
                    f"Lemon auto-filled the GST-compliant reference rate (₹{fx_q}/$ for {fx_date_lbl or 'invoice date'}). "
                    f"Confirm to report {_fmt_inr(rcm_tax)} tax and claim the exact same "
                    f"{_fmt_inr(rcm_tax)} right back — net cost ₹0."
                )
            else:
                on_date = f" on {inv_date_lbl}" if inv_date_lbl else ""
                plain_reason = (
                    f"Foreign software bill (${draft.usd_amount}{on_date}). Confirm the rupee exchange "
                    f"rate for the invoice/payment date (CGST Rule 34(2)) so Lemon reports {_fmt_inr(rcm_tax)} tax and claims the exact same "
                    f"{_fmt_inr(rcm_tax)} right back — net cost ₹0."
                )
            items.append(
                FounderInboxItem(
                    id=f"bill-{stored.bill_id}",
                    category=FounderInboxCategory.APPROVAL,
                    urgency=FounderInboxUrgency.HIGH,
                    title=f"Confirm dollar rate on {vendor}",
                    plain_reason=plain_reason,
                    rupee_impact=rcm_tax,
                    rupee_impact_label=f"{_fmt_inr(rcm_tax)} pass-through tax",
                    action_kind="fix_bill_field",
                    action_label="Confirm rate & save",
                    action_payload={
                        **common_bill_meta,
                        "bill_id": stored.bill_id,
                        "vendor_name": vendor,
                        "missing_field": "fx_rate",
                        "field_label": "Dollar to Rupee rate",
                        "current_value": str(fx_q),
                        "usd_amount": str(_q(draft.usd_amount)),
                        "fx_rate_source": draft.fx_rate_source,
                        "fx_rate_date": draft.fx_rate_date.isoformat() if draft.fx_rate_date else "",
                        **payload_extras,
                    },
                    ca_technical_details=(
                        f"Bill {stored.bill_id} ({draft.invoice_no or 'Foreign SaaS'}): "
                        f"CGST Rule 34(2) & Section 13(3) Time of Supply exchange rate ₹{fx_q}/USD"
                        + (f" ({fx_date_lbl})" if fx_date_lbl else "")
                        + (f" via {draft.fx_rate_source}" if draft.fx_rate_source else "")
                        + ". IGST 18% Reverse Charge under Section 5(3) IGST Act. "
                        + f"Pay {_fmt_inr(rcm_tax)} in GSTR-3B Table 3.1(d) & claim in Table 4(A)(3)."
                    ),
                )
            )
            continue

        inv_text = draft.invoice_no.strip()
        missing_inv = (
            not inv_text or "?" in inv_text or "UNCLEAR" in inv_text.upper()
        )
        if missing_inv:
            is_blurry = (
                draft.source == PurchaseBillSource.WHATSAPP_PHOTO
                or "?" in inv_text
                or "UNCLEAR" in inv_text.upper()
            )
            items.append(
                FounderInboxItem(
                    id=f"bill-{stored.bill_id}",
                    category=FounderInboxCategory.APPROVAL,
                    urgency=FounderInboxUrgency.HIGH,
                    title=(
                        f"Check blurry invoice number on {vendor}"
                        if is_blurry
                        else f"Missing invoice number on {vendor}"
                    ),
                    plain_reason=(
                        (
                            "This bill photo was a bit blurry. Confirm the invoice number below so "
                            f"Lemon can safely unlock {_fmt_inr(tax_sum)} in GST credit."
                        )
                        if is_blurry
                        else (
                            "This PDF did not have a clear invoice number field. Preview the file "
                            "below to confirm the invoice number, or remove it if it is not a GST bill for your company."
                        )
                    ),
                    rupee_impact=tax_sum,
                    rupee_impact_label=f"{_fmt_inr(tax_sum)} credit waiting",
                    action_kind="fix_bill_field",
                    action_label="Save & unlock credit",
                    action_payload={
                        **common_bill_meta,
                        "bill_id": stored.bill_id,
                        "vendor_name": vendor,
                        "missing_field": "invoice_no",
                        "field_label": "Invoice number on bill",
                        "current_value": draft.invoice_no,
                        "suggested_value": (
                            "SGP/2627/089"
                            if (ws.seeded and stored.bill_id == "BILL-06")
                            else ""
                        ),
                        **payload_extras,
                    },
                    ca_technical_details=(
                        f"Bill {stored.bill_id} | Confidence: {draft.confidence} | "
                        f"Vendor GSTIN: {draft.vendor_gstin or 'Missing'} | HSN: {draft.hsn_or_sac or 'N/A'}"
                    ),
                )
            )
            continue

        codes = {e.code for e in res.exceptions}
        special_title = ""
        primary_codes: frozenset[str] = frozenset()
        if codes & {
            "REVERSE_CHARGE_CHECK",
            "REVERSE_CHARGE_ANSWER_NEEDED",
            "RCM_RATE_UNKNOWN",
            "REVERSE_CHARGE_AND_GST_BOTH",
        }:
            special_title = f"Who pays the GST on {vendor}?"
            primary_codes = frozenset(
                {
                    "REVERSE_CHARGE_CHECK",
                    "REVERSE_CHARGE_ANSWER_NEEDED",
                    "RCM_RATE_UNKNOWN",
                    "REVERSE_CHARGE_AND_GST_BOTH",
                }
            )
        elif codes & {"OTHER_STATE_CGST_SGST_INELIGIBLE", "ITC_TIME_BARRED"}:
            special_title = f"Save {vendor} without GST credit"
            primary_codes = frozenset(
                {"OTHER_STATE_CGST_SGST_INELIGIBLE", "ITC_TIME_BARRED"}
            )
        elif "BUYER_GSTIN_MISSING" in codes:
            special_title = f"Your GST number is not on the {vendor} bill"
            primary_codes = frozenset({"BUYER_GSTIN_MISSING"})
        elif codes & {
            "GST_CHARGED_WITHOUT_VENDOR_GSTIN",
            "INVALID_VENDOR_GSTIN",
        }:
            special_title = f"Check the supplier GST number on {vendor}"
            primary_codes = frozenset(
                {"GST_CHARGED_WITHOUT_VENDOR_GSTIN", "INVALID_VENDOR_GSTIN"}
            )
        elif "BILL_ARITHMETIC_MISMATCH" in codes:
            special_title = f"Amounts do not add up on {vendor}"
            primary_codes = frozenset({"BILL_ARITHMETIC_MISMATCH"})
        elif "FUTURE_INVOICE_DATE" in codes:
            special_title = f"Check the date on {vendor}"
            primary_codes = frozenset({"FUTURE_INVOICE_DATE"})

        if special_title:
            primary_exc = next(
                (e for e in res.exceptions if e.code in primary_codes),
                res.exceptions[0],
            )
            needs_edit = bool(
                codes
                & {
                    "REVERSE_CHARGE_ANSWER_NEEDED",
                    "GST_CHARGED_WITHOUT_VENDOR_GSTIN",
                    "INVALID_VENDOR_GSTIN",
                    "BILL_ARITHMETIC_MISMATCH",
                    "FUTURE_INVOICE_DATE",
                    "RCM_RATE_UNKNOWN",
                }
            )
            items.append(
                FounderInboxItem(
                    id=f"bill-{stored.bill_id}",
                    category=FounderInboxCategory.APPROVAL,
                    urgency=FounderInboxUrgency.NORMAL,
                    title=special_title,
                    plain_reason=primary_exc.narration,
                    rupee_impact=_q(res.total_amount),
                    rupee_impact_label=f"{_fmt_inr(res.total_amount)} total",
                    action_kind="edit_bill" if needs_edit else "approve_bill",
                    action_label="Fix this bill" if needs_edit else "Approve & save",
                    action_payload={
                        **common_bill_meta,
                        "bill_id": stored.bill_id,
                        "vendor_name": vendor,
                        "invoice_no": draft.invoice_no,
                        **payload_extras,
                    },
                    ca_technical_details=(
                        f"Bill {stored.bill_id} ({draft.invoice_no or 'No Inv'}) | "
                        f"{primary_exc.code} | Vendor GSTIN: {draft.vendor_gstin or 'None'} | "
                        f"State: {res.vendor_state or 'N/A'}"
                    ),
                )
            )
            continue

        items.append(
            FounderInboxItem(
                id=f"bill-{stored.bill_id}",
                category=FounderInboxCategory.APPROVAL,
                urgency=FounderInboxUrgency.NORMAL,
                title=f"Approve bill from {vendor}",
                plain_reason=(
                    res.plain_english_summary
                    or "Quick check before Lemon adds this bill to your verified books."
                ),
                rupee_impact=_q(res.total_amount),
                rupee_impact_label=f"{_fmt_inr(res.total_amount)} total",
                action_kind="approve_bill",
                action_label="Approve & Save",
                action_payload={
                    **common_bill_meta,
                    "bill_id": stored.bill_id,
                    "vendor_name": vendor,
                    "invoice_no": draft.invoice_no,
                    **payload_extras,
                },
                ca_technical_details=(
                    f"Bill {stored.bill_id} ({draft.invoice_no}) | "
                    f"Vendor GSTIN: {draft.vendor_gstin or 'None'} | State: {res.vendor_state or 'N/A'}"
                ),
            )
        )

    # Say first why AI did not read a waiting bill (budget used up, key refused, ...).
    ai_notes = {f"bill-{b.bill_id}": b.draft.ai_note for b in ws.pending_bills if b.draft.ai_note}
    items = [
        item.model_copy(update={"plain_reason": f"{ai_notes[item.id]} {item.plain_reason}"})
        if item.id in ai_notes and ai_notes[item.id] not in item.plain_reason
        else item
        for item in items
    ]

    # 2. Sales / Courier COD & Weight disputes
    sales = ws.latest_sales_recon
    if sales is not None:
        if sales.cod_pending_total > ZERO:
            items.append(
                FounderInboxItem(
                    id="sales-cod-pending",
                    category=FounderInboxCategory.MONEY_RECOVERY,
                    urgency=FounderInboxUrgency.HIGH,
                    title="Shiprocket COD cash not yet paid to your bank",
                    plain_reason=(
                        f"Customers paid {_fmt_inr(sales.cod_pending_total)} in cash on delivery, "
                        "but Shiprocket hasn't settled it to your bank account yet."
                    ),
                    rupee_impact=_q(sales.cod_pending_total),
                    rupee_impact_label=f"{_fmt_inr(sales.cod_pending_total)} cash pending",
                    action_kind="review_cod",
                    action_label="See order in Money & Tax",
                    action_payload={"target_tab": "this_month"},
                    ca_technical_details=(
                        f"Sales Recon ({sales.recon_date.isoformat()}): "
                        f"COD pending remittance {_fmt_inr(sales.cod_pending_total)}; "
                        f"Bank received {_fmt_inr(sales.bank_received_total)}."
                    ),
                )
            )
        if sales.weight_discrepancy_total > ZERO:
            items.append(
                FounderInboxItem(
                    id="sales-weight-dispute",
                    category=FounderInboxCategory.MONEY_RECOVERY,
                    urgency=FounderInboxUrgency.NORMAL,
                    title="Courier overcharged for parcel weight",
                    plain_reason=(
                        f"Your courier billed {_fmt_inr(sales.weight_discrepancy_total)} extra "
                        "for weight differences. Raise a dispute ticket in Shiprocket to claim it back."
                    ),
                    rupee_impact=_q(sales.weight_discrepancy_total),
                    rupee_impact_label=f"{_fmt_inr(sales.weight_discrepancy_total)} dispute",
                    action_kind="review_cod",
                    action_label="See details in Money & Tax",
                    action_payload={"target_tab": "this_month"},
                    ca_technical_details=(
                        f"Sales Recon ({sales.recon_date.isoformat()}): "
                        f"Weight discrepancy {_fmt_inr(sales.weight_discrepancy_total)} flagged in shipping ledger."
                    ),
                )
            )

        for problem_index, problem in enumerate(sales.exceptions, start=1):
            refs = _sales_exception_order_refs(problem.metadata)
            ref_text = ", ".join(refs) if refs else "the affected entry"
            narration = problem.narration.strip() or problem.code
            if refs and not all(ref in narration for ref in refs):
                reason_text = f"Affected order(s): {ref_text}. {narration}"
            else:
                reason_text = narration
            impact = abs(_q(problem.amount_diff))
            if impact > ZERO:
                impact_value: Decimal | None = impact
                impact_label = f"{_fmt_inr(impact)} at risk"
            else:
                impact_value = None
                impact_label = "Needs your confirmation"
            slug = re.sub(r"[^A-Za-z0-9]+", "-", ref_text).strip("-").lower() or "sales"
            items.append(
                FounderInboxItem(
                    id=f"sales-problem-{problem_index}-{problem.code.lower()}-{slug}",
                    category=FounderInboxCategory.MONEY_RECOVERY,
                    urgency=(
                        FounderInboxUrgency.HIGH
                        if problem.severity == SafeEndState.HARD_INTEGRITY_BLOCK
                        or impact > ZERO
                        else FounderInboxUrgency.NORMAL
                    ),
                    title=_sales_exception_title(problem.code, ref_text),
                    plain_reason=reason_text,
                    rupee_impact=impact_value,
                    rupee_impact_label=impact_label,
                    action_kind="review_cod",
                    action_label="See order in Money & Tax",
                    action_payload={
                        "target_tab": "this_month",
                        "code": problem.code,
                        "severity": problem.severity.value,
                        "order_ids": refs,
                        "order_id": refs[0] if refs else "",
                        "amount_diff": str(impact),
                        "return_period": sales.return_period,
                    },
                    ca_technical_details=(
                        f"Sales Recon ({sales.recon_date.isoformat()}): {problem.code} | "
                        f"Severity: {problem.severity.value} | Order(s): {ref_text} | "
                        f"Amount: {_fmt_inr(impact)} | {narration}"
                    ),
                )
            )

    # 3. GSTR-2B supplier nudges -> 1-click WhatsApp reminders
    g2b = ws.latest_gstr2b_recon
    if g2b is not None:
        for idx, nudge in enumerate(g2b.whatsapp_nudges, start=1):
            items.append(
                FounderInboxItem(
                    id=f"nudge-{idx}-{nudge.invoice_no}",
                    category=FounderInboxCategory.MONEY_RECOVERY,
                    urgency=FounderInboxUrgency.HIGH,
                    title=f"{nudge.vendor_name} hasn't uploaded your bill",
                    plain_reason=(
                        f"Your supplier hasn't reported invoice {nudge.invoice_no} to the GST portal yet. "
                        f"Send them a quick WhatsApp message so you don't lose {_fmt_inr(nudge.stuck_itc)}."
                    ),
                    rupee_impact=_q(nudge.stuck_itc),
                    rupee_impact_label=f"{_fmt_inr(nudge.stuck_itc)} credit at risk",
                    action_kind="copy_whatsapp",
                    action_label="Copy WhatsApp reminder",
                    action_payload={
                        "vendor_name": nudge.vendor_name,
                        "invoice_no": nudge.invoice_no,
                        "whatsapp_text": nudge.whatsapp_message,
                        "wa_me_url": nudge.wa_me_url,
                    },
                    ca_technical_details=(
                        f"Supplier GSTIN: {nudge.vendor_gstin} | Invoice {nudge.invoice_no} | "
                        f"Status: {nudge.issue_status.value} | GSTR-2B period: {g2b.return_period}"
                    ),
                )
            )

    # 4. Entity-aware upcoming deadlines (quietly hidden until brand is onboarded)
    if not needs_onboarding:
        active_date = as_of or (
            ws.latest_sales_recon.recon_date
            if ws.latest_sales_recon is not None
            else default_today_ist()
        )
        has_rcm = ws.verified_rcm_igst_payable > ZERO or any(
            b.result.is_rcm for b in ws.pending_bills
        )
        profile = ws.brand_profile
        cal_req = ComplianceProfileRequest(
            brand_name=profile.brand_name,
            entity_type=profile.entity_type,
            brand_state=profile.brand_state,
            brand_gstin=profile.brand_gstin,
            prior_fy_turnover_inr=profile.prior_fy_turnover_inr,
            aato_inr=profile.prior_fy_turnover_inr,
            gst_registered=bool(profile.brand_gstin.strip()),
            qrmp_opted=False,
            exports_goods=False,
            export_turnover_inr=ZERO,
            uses_foreign_saas_usd=False,
            runs_meta_india_ads=False,
            buys_from_micro_small_vendors=False,
            plans_trademark_filing=False,
            workspace_signals=extract_workspace_signals(ws),
            as_of_date=active_date,
            horizon_days=45,
        )
        cal = build_compliance_calendar(cal_req)
        shown_deadlines = 0
        for dl in cal.deadlines:
            if (
                profile.entity_type == EntityType.PROPRIETORSHIP
                and dl.category == DeadlineCategory.ROC_MCA
            ):
                continue
            if shown_deadlines >= 3:
                break
            shown_deadlines += 1
            urgent = dl.urgency in {DeadlineUrgency.DUE_TODAY, DeadlineUrgency.URGENT}
            days_txt = (
                "Due today"
                if dl.days_remaining == 0
                else (
                    "1 day left"
                    if dl.days_remaining == 1
                    else f"In {dl.days_remaining} days"
                )
            )
            target_action = (
                "open_filing"
                if dl.category == DeadlineCategory.GST
                else ("open_roc" if dl.category == DeadlineCategory.ROC_MCA else "open_compliance")
            )
            entity_lbl = profile.entity_type.value.replace("_", " ").upper()
            gstin_lbl = profile.brand_gstin.strip() or "Unregistered"
            form_u = dl.form_code.upper()
            if "ADVANCE" in form_u or "advance income tax" in dl.title.lower():
                clean_action = (
                    f"Applies to {profile.brand_name} ({entity_lbl}) only if your estimated "
                    "FY 2026-27 income tax liability is ₹10,000 or more. Skip if profits are below threshold."
                )
            elif "GSTR-1" in form_u:
                clean_action = (
                    f"Applies to {profile.brand_name} (GSTIN {gstin_lbl}, {profile.brand_state}). "
                    "Review this month's sales invoices and credit notes in Monthly Filing before submitting."
                )
            elif "GSTR-3B" in form_u:
                clean_action = (
                    f"Applies to {profile.brand_name} (GSTIN {gstin_lbl}, {profile.brand_state}). "
                    + (
                        "Review your GST summary, pay foreign software RCM in cash, and file your monthly GSTR-3B."
                        if has_rcm
                        else "Review your sales tax and purchase credits in Monthly Filing, then pay any net GST due."
                    )
                )
            elif "IMS" in form_u:
                clean_action = (
                    f"Applies to {profile.brand_name}. Accept, hold, or reject supplier bills in Monthly Filing "
                    "before the 14th so only valid tax credits flow into your return."
                )
            else:
                base_action = re.sub(r"\s+in\s+F\d+\b", "", dl.plain_english_action)
                base_action = re.sub(r"\s{2,}", " ", base_action).strip()
                clean_action = f"Applies to {profile.brand_name} ({entity_lbl}): {base_action}"

            items.append(
                FounderInboxItem(
                    id=f"deadline-{dl.deadline_id}",
                    category=FounderInboxCategory.DEADLINE,
                    urgency=(
                        FounderInboxUrgency.HIGH if urgent else FounderInboxUrgency.NORMAL
                    ),
                    title=f"{dl.title} ({days_txt})",
                    plain_reason=clean_action,
                    rupee_impact=None,
                    rupee_impact_label=dl.due_date.strftime("%d %b %Y"),
                    action_kind=target_action,
                    action_label=(
                        "Open Monthly Filing"
                        if dl.category == DeadlineCategory.GST
                        else "Open compliance calendar"
                    ),
                    action_payload={
                        "due_date": dl.due_date.isoformat(),
                        "brand_name": profile.brand_name,
                        "entity_type": profile.entity_type.value,
                    },
                    ca_technical_details=(
                        f"{profile.brand_name} ({profile.entity_type.value}, GSTIN {gstin_lbl}, {profile.brand_state}) | "
                        f"{dl.form_code} | {dl.law_reference} | {dl.penalty_or_interest_note}"
                    ),
                )
            )

    # Monthly snapshot in plain numbers
    money_in = _q(sales.bank_received_total) if sales is not None else ZERO
    if g2b is not None:
        safe_credit = _q(g2b.safe_claimable_itc_table_4a5 + g2b.rcm_itc_table_4a3)
        at_risk_2b = _q(g2b.at_risk_itc_missing_or_mismatch)
    else:
        safe_credit = _q(ws.verified_goods_itc + ws.verified_services_itc)
        at_risk_2b = ZERO

    sales_problem_risk = ZERO
    if sales is not None:
        for problem in sales.exceptions:
            if problem.code in _SALES_MONEY_COVERED_CODES:
                continue
            sales_problem_risk = _q(sales_problem_risk + abs(_q(problem.amount_diff)))

    money_at_risk = _q(
        at_risk_2b
        + (sales.cod_pending_total if sales is not None else ZERO)
        + (sales.weight_discrepancy_total if sales is not None else ZERO)
        + sales_problem_risk
    )

    action_items_count = sum(
        1 for it in items if it.category != FounderInboxCategory.DEADLINE
    )
    high_action_count = sum(
        1
        for it in items
        if it.category != FounderInboxCategory.DEADLINE
        and it.urgency == FounderInboxUrgency.HIGH
    )
    high_count = sum(1 for it in items if it.urgency == FounderInboxUrgency.HIGH)

    if needs_onboarding:
        headline = "Welcome to Lemon"
        subline = "Take 30 seconds to tell us about your brand, or explore with a sample store."
    elif action_items_count == 0 and len(items) == 0:
        headline = "You're all caught up"
        subline = "Your books are balanced and nothing needs your attention right now."
    elif action_items_count == 0:
        headline = "Your books look clean"
        subline = f"Just {len(items)} upcoming date(s) to keep on your radar."
    else:
        plural = "" if action_items_count == 1 else "s"
        headline = f"{action_items_count} quick thing{plural} to check"
        subline = (
            "Tap any item on the left to review and clear it in one click."
            if high_action_count == 0
            else f"{high_action_count} need your quick confirmation before filing."
        )

    snapshot = FounderMonthlySnapshot(
        money_in_inr=money_in,
        bills_credit_safe_inr=safe_credit,
        money_at_risk_inr=money_at_risk,
        pending_count=action_items_count,
        total_bills=ws.total_bills,
        books_balanced=ws.books_balanced,
        seeded=ws.seeded,
    )

    return FounderInboxResponse(
        safe_end_state=(
            SafeEndState.NEEDS_REVIEW if high_count > 0 else SafeEndState.AUTO_VERIFIED
        ),
        needs_onboarding=needs_onboarding,
        headline=headline,
        subline=subline,
        snapshot=snapshot,
        items=tuple(items),
        brand_profile=ws.brand_profile,
    )
