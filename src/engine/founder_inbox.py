"""Deterministic Founder-First Inbox Aggregator.

Pure symbolic Decimal engine (zero AI/HTTP imports, zero float() or float literals).
Translates saved SQLite books, pending bills, COD/weight disputes, GSTR-2B nudges,
and statutory calendars into a calm, jargon-free To-Do list with technical tax
codes tucked strictly into `ca_technical_details`.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from datetime import date, datetime
from decimal import Decimal

from src.engine.compliance_schemes import (
    build_compliance_calendar,
    extract_workspace_signals,
)
from src.engine.autopilot import HELD_CODE, number_note
from src.engine.bank_text import day as _day
from src.engine.gst import _q, _q_fx, format_fx_rate
from src.engine.gstr2b import _norm_relaxed_inv
from src.engine.inbox_sales import (
    MONTH_NAMES,
    month_label,
    sales_money_cards,
    sales_month_cards,
    sales_risk,
)
from src.engine.inbox_sales import format_inr as _fmt_inr
from src.engine.purchase_bills import (
    BLOCKED_SAC_CODES,
    COMPARE_IT,
    UNCONFIRMED_CODES,
    is_clean_bill_for_bulk_approval,
)
from src.engine.reading_record import bill_to_compare
from src.engine.same_question import question_key
from src.engine.vendor_reminders import (
    build_invoice_email_template,
    india_day,
    nudge_status_for,
)
from src.ingest.second_look import INVOICE_DATE, TOTAL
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
    ReconciliationException,
    ReverseChargeKind,
    SafeEndState,
    StoredPurchaseBill,
    VendorNudgeLogRecord,
    WorkspaceGSTR2BSnapshot,
    WorkspaceSalesMonth,
    WorkspaceStateResponse,
    default_today_ist,
)
from src.schemas.bills import SELL_OR_USE_QUESTION

ZERO = Decimal("0.00")
ONE = Decimal("1.00")
_GST_NUMBER_CODES = frozenset({"GST_CHARGED_WITHOUT_VENDOR_GSTIN", "INVALID_VENDOR_GSTIN"})
_UNCONFIRMED_TITLES = {
    "DATE_NOT_CONFIRMED": "Check the date on the bill from {}",
    "BILL_NUMBER_NOT_CONFIRMED": "Check the bill number from {}",
    "SUPPLIER_NAME_NOT_CONFIRMED": "Is this bill from {}?",
    "TOTAL_NOT_CONFIRMED": "Check the total on the bill from {}",
    "GST_NUMBER_NOT_CONFIRMED": "Check the supplier GST number on {}",
}


def _month_year_from_date(dt: date) -> str:
    return f"{MONTH_NAMES[dt.month - 1]} {dt.year}"


def _bill_exception(
    result: PurchaseBillResult, code: str
) -> ReconciliationException | None:
    return next((exc for exc in result.exceptions if exc.code == code), None)


def _workspace_has_rcm(ws: WorkspaceStateResponse) -> bool:
    if _q(ws.verified_rcm_igst_payable) > ZERO:
        return True
    if any(stored.result.is_rcm for stored in ws.pending_bills):
        return True
    for stored in ws.verified_bills:
        res = stored.result
        if _q(res.rcm_igst_payable + res.rcm_cgst_payable + res.rcm_sgst_payable) > ZERO:
            return True
    return False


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
        "fx_rate": format_fx_rate(draft.fx_rate),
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


def _code_choice(draft: PurchaseBillDraft) -> list[dict[str, object]]:
    """One tap for what the QR code says, when nothing else about the bill is open.

    Not for a total: with a new total, the amounts before GST and the GST have to change too.
    """
    says = draft.unconfirmed
    if TOTAL in says or any(not value or draft.qr_details.get(detail) != value for detail, value in says.items()):
        return []
    values = {
        detail: datetime.strptime(value, "%d-%m-%Y").date().isoformat()
        if detail == INVOICE_DATE
        else value
        for detail, value in says.items()
    }
    label = f"Use {next(iter(says.values()))}" if len(says) == 1 else "Use what the QR code says"
    return [{"label": label, "body": {"founder_approved": True, **values}}]


def _bill_choices(stored: StoredPurchaseBill) -> list[dict[str, object]]:
    result = stored.result
    draft = stored.draft
    codes = {e.code for e in result.exceptions}
    if codes & {"TAMPERED_DOCUMENT", "SAME_INVOICE_DIFFERENT_AMOUNT"}:
        return []
    if codes & UNCONFIRMED_CODES:
        return _code_choice(draft)
    if result.sec_17_5_blocked or "SEC_17_5_BLOCKED_CREDIT" in codes:
        choices: list[dict[str, object]] = [
            {"label": "Yes, save without GST credit", "body": {"founder_approved": True}}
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
    if codes & _GST_NUMBER_CODES:
        known_number: list[dict[str, object]] = [
            {
                "label": f"The bill shows {draft.known_gstin}",
                # Says nothing about the rest of the bill, so Lemon checks that as usual.
                "body": {"founder_approved": False, "vendor_gstin": draft.known_gstin},
            }
        ]
        return [
            *(known_number if draft.known_gstin else []),
            {
                "label": "Save without GST credit",
                "body": {"founder_approved": True, "claim_credit": False},
            }
        ]
    if "FX_RATE_DIFFERENCE" in codes:
        fx_exc = _bill_exception(result, "FX_RATE_DIFFERENCE")
        meta = fx_exc.metadata if fx_exc is not None else {}
        try:
            sys_rate = _q_fx(Decimal(str(meta.get("system_rate") or draft.fx_rate)))
            sys_inr = _q(Decimal(str(meta.get("system_inr") or result.total_amount)))
            imp_rate = _q_fx(Decimal(str(meta.get("implied_rate") or "0")))
            imp_inr = _q(Decimal(str(meta.get("stated_inr") or "0")))
        except Exception:
            sys_rate, sys_inr, imp_rate, imp_inr = ZERO, ZERO, ZERO, ZERO
        if sys_rate > ZERO and imp_rate > ZERO and sys_inr > ZERO and imp_inr > ZERO:
            return [
                {
                    "label": (
                        f"Use the official rate "
                        f"(₹{format_fx_rate(sys_rate)} → {_fmt_inr(sys_inr)})"
                    ),
                    "body": {
                        "founder_approved": True,
                        "fx_rate": str(sys_rate),
                        "taxable_value": str(sys_inr),
                        "total_amount": str(sys_inr),
                        "fx_rate_source": draft.fx_rate_source
                        or "CGST Rule 34(2) reference rate",
                    },
                },
                {
                    "label": (
                        f"Use the rate on the bill or card "
                        f"(₹{format_fx_rate(imp_rate)} → {_fmt_inr(imp_inr)})"
                    ),
                    "body": {
                        "founder_approved": True,
                        "fx_rate": str(imp_rate),
                        "taxable_value": str(imp_inr),
                        "total_amount": str(imp_inr),
                        "fx_rate_source": "Invoice / card statement rate (founder confirmed)",
                    },
                },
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
    if (
        "TAX_CLASSIFICATION_NEEDS_REVIEW" in codes
        and draft.tax_classifier_reason == SELL_OR_USE_QUESTION
    ):
        return [
            {
                "label": "To sell or make products",
                "body": {"founder_approved": True, "founder_category": "inventory_goods"},
            },
            {
                "label": "Own use, no GST credit",
                "body": {"founder_approved": True, "founder_category": "blocked_sec_17_5"},
            },
        ]
    return [{"label": "Approve & save", "body": {"founder_approved": True}}]


def _card_months(card: FounderInboxItem) -> list[str]:
    months = card.action_payload.get("return_periods")
    return [str(month) for month in months] if isinstance(months, list) else []


def _bill_meta(stored: StoredPurchaseBill) -> dict[str, object]:
    """What every card about one bill sends along, so the page can show the bill."""
    draft, res = stored.draft, stored.result
    return {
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
        "vendor_memory_id": draft.vendor_memory_id,
        "vendor_memory_label": draft.vendor_memory_label,
        "vendor_memory_tds_section": draft.vendor_memory_tds_section,
    }


def _date_cards(
    checks: Sequence[WorkspaceGSTR2BSnapshot], booked: Sequence[StoredPurchaseBill]
) -> dict[str, FounderInboxItem]:
    """One card for each booked bill that the supplier filed with another date, by bill."""
    by_id = {stored.bill_id: stored for stored in booked}
    cards: dict[str, FounderInboxItem] = {}
    for check in checks:
        for asked in check.date_questions:
            stored = by_id.get(asked.bill_id)
            if stored is None or asked.bill_id in cards:
                continue
            filed = asked.filed_date.isoformat()
            reason = (
                f"Your books say {_day(asked.books_date)} for bill {asked.invoice_no}, but the "
                f"supplier filed it as {_day(asked.filed_date)} in the GST records. Look at the "
                "bill, correct the date if it is wrong, and save."
            )
            if asked.is_other_month:
                reason += " The date decides which month the bill belongs to."
            cards[asked.bill_id] = FounderInboxItem(
                id=f"bill-date-{asked.bill_id}",
                category=FounderInboxCategory.APPROVAL,
                urgency=(
                    FounderInboxUrgency.HIGH
                    if asked.is_other_month
                    else FounderInboxUrgency.NORMAL
                ),
                title=f"Check the date of {asked.vendor_name} bill {asked.invoice_no}",
                plain_reason=reason,
                rupee_impact=_q(asked.gst),
                rupee_impact_label=f"{_fmt_inr(asked.gst)} GST",
                action_kind="edit_bill",
                action_label="Save this bill",
                action_payload={
                    **_bill_meta(stored),
                    "bill_id": asked.bill_id,
                    "vendor_name": asked.vendor_name,
                    "invoice_no": asked.invoice_no,
                    "bill_fields": _bill_fields(stored.draft),
                    "problems": [{"code": "GST_RECORD_DATE_DIFFERS", "text": reason}],
                    # Saving says that the founder compared the dates, whichever one is right.
                    "main_body": {"gst_record_date": filed},
                    "choices": [
                        {
                            "label": f"Use {_day(asked.filed_date)}",
                            "body": {
                                "founder_approved": True,
                                "invoice_date": filed,
                                "gst_record_date": filed,
                            },
                        }
                    ],
                    "read_category": stored.result.category.value,
                    "read_reverse_charge": stored.result.rcm_kind.value,
                    "clean_approvable": False,
                    "is_booked": True,
                },
                ca_technical_details=(
                    f"GSTR-2B {check.return_period}: GST_RECORD_DATE_DIFFERS | Bill: "
                    f"{asked.bill_id} | Books: {asked.books_date.isoformat()} | Filed: {filed}"
                ),
            )
    return cards


def _compare_card(stored: StoredPurchaseBill) -> FounderInboxItem:
    """"Is this bill right?", about one bill that Lemon booked by itself."""
    res = stored.result
    vendor = res.vendor_name.strip() or "this supplier"
    is_foreign = (stored.draft.currency or "INR").strip().upper() not in {"", "INR"}
    question = (
        "Lemon booked this bill by itself. Compare what it read with the bill below. Your answer "
        "shows how often Lemon reads a bill right."
    )
    amount = (
        f"{stored.draft.currency.strip().upper()} {_q(stored.draft.usd_amount)}"
        if is_foreign
        else _fmt_inr(res.total_amount)
    )
    read = [
        ("Supplier", res.vendor_name.strip()),
        *([] if is_foreign else [("GST number", res.vendor_gstin)]),
        ("Bill number", res.invoice_no),
        ("Date", _day(res.invoice_date) if res.invoice_date else ""),
        ("Total", amount),
    ]
    return FounderInboxItem(
        id=f"bill-compare-{stored.bill_id}",
        category=FounderInboxCategory.APPROVAL,
        urgency=FounderInboxUrgency.NORMAL,
        title=f"Is this bill from {vendor} right?",
        plain_reason=question,
        rupee_impact=_q(res.total_amount),
        rupee_impact_label=f"{_fmt_inr(res.total_amount)} total",
        action_kind="edit_bill",
        action_label="Yes, it is right",
        action_payload={
            **_bill_meta(stored),
            "bill_id": stored.bill_id,
            "vendor_name": vendor,
            "invoice_no": res.invoice_no,
            "bill_fields": _bill_fields(stored.draft),
            "read_details": [
                {"label": label, "value": value or "None found"} for label, value in read
            ],
            "is_optional": True,
            "main_body": {"compared": "yes"},
            "choices": [{"label": "Skip", "body": {"compared": "skipped"}}],
            "read_category": res.category.value,
            "read_reverse_charge": res.rcm_kind.value,
            "clean_approvable": False,
            "is_booked": True,
        },
        ca_technical_details=(
            f"Bill {stored.bill_id} ({res.invoice_no or 'No Inv'}) | Booked by Autopilot | "
            f"Read by {stored.draft.extractor_mode}"
        ),
    )


def _late_bill_cards(
    checks: Sequence[WorkspaceGSTR2BSnapshot], *, date_asked: Collection[str]
) -> list[FounderInboxItem]:
    cards: list[FounderInboxItem] = []
    for g2b, late in ((check, bill) for check in checks for bill in check.late_bills):
        if late.bill_id in date_asked:
            continue  # a bill with the wrong date only looks late
        reported_period = g2b.return_period.strip()
        bill_period = late.return_period.strip()
        period = bill_period or reported_period
        if late.invoice_date is not None:
            bill_month = _month_year_from_date(late.invoice_date)
        else:
            bill_month = "old"
        reported_label = month_label(reported_period or bill_period) or "this month"
        vendor = late.vendor_name.strip() or "A supplier"
        invoice_ref = late.invoice_no.strip() or late.bill_id.strip() or "bill"
        gst_amount = _q(late.gst)
        reason = (
            f"Your {bill_month} bill {invoice_ref} has {_fmt_inr(gst_amount)} GST. "
            f"The supplier reported it in {reported_label}, so the credit is in that "
            "month's return. Did you claim it before?"
        )
        if gst_amount > ZERO:
            impact: Decimal | None = gst_amount
            impact_label = f"{_fmt_inr(gst_amount)} GST credit waiting"
        else:
            impact = None
            impact_label = "Needs your confirmation"
        cards.append(
            FounderInboxItem(
                id=f"late-credit-{late.bill_id}-{period}",
                category=FounderInboxCategory.MONEY_RECOVERY,
                urgency=(
                    FounderInboxUrgency.HIGH
                    if gst_amount > ZERO
                    else FounderInboxUrgency.NORMAL
                ),
                title=f"{vendor} reported an old bill only now",
                plain_reason=reason,
                rupee_impact=impact,
                rupee_impact_label=impact_label,
                action_kind="confirm_late_credit",
                action_label="Not claimed before",
                action_payload={
                    "bill_id": late.bill_id,
                    "return_period": period,
                    "vendor_name": late.vendor_name,
                    "invoice_no": late.invoice_no,
                    "choices": [
                        {"label": "Not claimed before", "choice": "claim"},
                        {"label": "Already claimed", "choice": "already_claimed"},
                    ],
                },
                ca_technical_details=(
                    f"GSTR-2B {period}: LATE_SUPPLIER_CREDIT_CONFIRM | "
                    f"Bill: {late.bill_id} | Supplier: {late.vendor_name} | "
                    f"Invoice: {late.invoice_no} | GST: {_fmt_inr(gst_amount)}"
                ),
            )
        )
    return cards


def _foreign_ca_details(
    stored: StoredPurchaseBill,
    res: PurchaseBillResult,
    draft: PurchaseBillDraft,
    cur: str,
) -> str:
    fx_q = _q_fx(draft.fx_rate)
    rate_part = (
        f"CGST Rule 34(2) & Section 13(3) Time of Supply exchange rate "
        f"₹{format_fx_rate(fx_q)} per {cur}"
        if fx_q > ZERO
        else (
            "CGST Rule 34(2) & Section 13(3) Time of Supply exchange rate: "
            f"no rate yet for {cur}"
        )
    )
    extras: list[str] = [rate_part]
    if draft.fx_rate_source:
        extras.append(f"via {draft.fx_rate_source}")
    if draft.fx_rate_date:
        extras.append(f"({draft.fx_rate_date.strftime('%d %b %Y')})")
    rcm_tax = _q(res.rcm_igst_payable)
    if rcm_tax > ZERO:
        pay_claim = (
            f"Pay {_fmt_inr(rcm_tax)} in GSTR-3B Table 3.1(d) & claim in Table 4(A)(2)."
        )
    else:
        pay_claim = (
            "Report the reverse-charge GST in GSTR-3B Table 3.1(d) & claim it in "
            "Table 4(A)(2)."
        )
    return (
        f"Bill {stored.bill_id} ({draft.invoice_no or 'Foreign SaaS'}): "
        + " ".join(extras)
        + ". IGST 18% Reverse Charge under Section 5(3) IGST Act. "
        + pay_claim
    )


def _stopped_or_undone(vendor: str, codes: set[str]) -> tuple[str, str, str, str] | None:
    """Code, title, action and button of a bill whose card must come before any other question."""
    if "TAMPERED_DOCUMENT" in codes:
        # No approval and no editing: this file is never booked.
        return "TAMPERED_DOCUMENT", f"Do not pay {vendor}", "remove_bill", "Remove this bill"
    if "SAME_INVOICE_DIFFERENT_AMOUNT" in codes:
        return (
            "SAME_INVOICE_DIFFERENT_AMOUNT",
            f"Two {vendor} bills have the same number",
            "edit_bill",
            "Fix this bill",
        )
    if HELD_CODE in codes:
        return HELD_CODE, f"You took out the {vendor} bill", "approve_bill", "Approve & save"
    return None


_DEADLINE_PAGES = {
    DeadlineCategory.GST: ("open_filing", "Open Monthly Filing"),
    DeadlineCategory.TDS: ("open_tds", "Open TDS"),
    DeadlineCategory.ROC_MCA: ("open_roc", "See your due dates"),
}


def _inbox_rank(item: FounderInboxItem) -> int:
    if item.urgency != FounderInboxUrgency.HIGH:
        return 2
    return 0 if item.category == FounderInboxCategory.DEADLINE else 1


def build_founder_inbox(
    ws: WorkspaceStateResponse,
    *,
    as_of: date | None = None,
    sales_months: Sequence[WorkspaceSalesMonth] | None = None,
    gstr2b_months: Sequence[WorkspaceGSTR2BSnapshot] | None = None,
    nudge_logs: Sequence[VendorNudgeLogRecord] = (),
) -> FounderInboxResponse:
    """Build a calm, plain-English action inbox & monthly snapshot from SQLite state."""
    needs_onboarding = (
        not ws.is_sample_company
        and not ws.brand_profile.brand_name.strip()
        and not ws.brand_profile.brand_gstin.strip()
    )
    if gstr2b_months is None:
        g2b_list: list[WorkspaceGSTR2BSnapshot] = (
            [ws.latest_gstr2b_recon] if ws.latest_gstr2b_recon is not None else []
        )
    else:
        g2b_list = list(gstr2b_months)

    items: list[FounderInboxItem] = []

    # 1. Pending purchase bills -> plain-English approvals or quick field fixes
    for stored in ws.pending_bills:
        res = stored.result
        draft = stored.draft
        vendor = res.vendor_name.strip() or stored.bill_id
        tax_sum = _q(res.cgst + res.sgst + res.igst)
        common_bill_meta = _bill_meta(stored)
        clean_ok, _clean_reason = is_clean_bill_for_bulk_approval(
            draft,
            res,
            brand_state=ws.brand_profile.brand_state,
            brand_gstin=ws.brand_profile.brand_gstin,
        )
        payload_extras: dict[str, object] = {
            "bill_fields": _bill_fields(draft),
            "problems": _bill_problems(res),
            "choices": _bill_choices(stored),
            "read_category": res.category.value,
            "read_reverse_charge": res.rcm_kind.value,
            "clean_approvable": clean_ok,
        }
        codes = {e.code for e in res.exceptions}

        plain_card = _stopped_or_undone(vendor, codes)
        if plain_card is not None:
            code, title, action_kind, action_label = plain_card
            why = _bill_exception(res, code)
            items.append(
                FounderInboxItem(
                    id=f"bill-{stored.bill_id}",
                    category=FounderInboxCategory.APPROVAL,
                    urgency=FounderInboxUrgency.HIGH,
                    title=title,
                    plain_reason=why.narration if why else res.plain_english_summary,
                    rupee_impact=_q(abs(res.total_amount)),
                    rupee_impact_label=f"{_fmt_inr(abs(res.total_amount))} total",
                    action_kind=action_kind,
                    action_label=action_label,
                    action_payload={
                        **common_bill_meta,
                        "bill_id": stored.bill_id,
                        "vendor_name": vendor,
                        "invoice_no": draft.invoice_no,
                        **payload_extras,
                    },
                    ca_technical_details=(
                        f"Bill {stored.bill_id} ({draft.invoice_no or 'No Inv'}) | {code} | "
                        "Not in the books."
                    ),
                )
            )
            continue

        unsure = [e for e in res.exceptions if e.code in UNCONFIRMED_CODES]
        if unsure:
            # Before every other question: their buttons save the bill with its date and number.
            items.append(
                FounderInboxItem(
                    id=f"bill-{stored.bill_id}",
                    category=FounderInboxCategory.APPROVAL,
                    urgency=FounderInboxUrgency.HIGH,
                    title=(
                        _UNCONFIRMED_TITLES[unsure[0].code].format(vendor)
                        if len(unsure) == 1
                        else f"Check {len(unsure)} details on the bill from {vendor}"
                    ),
                    plain_reason=(
                        unsure[0].narration
                        if len(unsure) == 1
                        else "".join(e.narration.removesuffix(COMPARE_IT) for e in unsure)
                        + "Compare them with the bill, correct what is wrong, and save."
                    )
                    + (
                        " If Lemon read the bill right, ask the supplier why the code differs."
                        if any(
                            seen and draft.qr_details.get(detail) == seen
                            for detail, seen in draft.unconfirmed.items()
                        )
                        else ""
                    )
                    + (
                        " The photo was hard to read, so check the amounts too."
                        if "LOW_EXTRACTION_CONFIDENCE" in codes
                        else ""
                    ),
                    rupee_impact=_q(res.total_amount),
                    rupee_impact_label=f"{_fmt_inr(res.total_amount)} total",
                    action_kind="edit_bill",
                    action_label="Save this bill",
                    action_payload={
                        **common_bill_meta,
                        "bill_id": stored.bill_id,
                        "vendor_name": vendor,
                        "invoice_no": draft.invoice_no,
                        **payload_extras,
                        "problems": [{"code": e.code, "text": e.narration} for e in unsure],
                    },
                    ca_technical_details=(
                        f"Bill {stored.bill_id} ({draft.invoice_no or 'No Inv'}) | "
                        f"{', '.join(e.code for e in unsure)} | "
                        f"Vendor GSTIN: {draft.vendor_gstin or 'None'}"
                    ),
                )
            )
            continue

        if res.sec_17_5_blocked:
            blocked_exc = _bill_exception(res, "SEC_17_5_BLOCKED_CREDIT")
            blocked_reason = (
                blocked_exc.narration
                if blocked_exc is not None
                else (
                    "This looks like food, drinks or personal use. GST credit cannot "
                    "be claimed on it."
                )
            )
            items.append(
                FounderInboxItem(
                    id=f"bill-{stored.bill_id}",
                    category=FounderInboxCategory.APPROVAL,
                    urgency=FounderInboxUrgency.HIGH,
                    title=f"Is the {vendor} bill food or personal use?",
                    plain_reason=blocked_reason,
                    rupee_impact=_q(res.total_amount),
                    rupee_impact_label=f"{_fmt_inr(res.total_amount)} expense",
                    action_kind="acknowledge_blocked",
                    action_label="Yes, save without GST credit",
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
                        "routed to GSTR-3B Table 4(B)(1) and expensed in P&L."
                    ),
                )
            )
            continue

        is_foreign_rcm = res.is_rcm and res.rcm_kind in {
            ReverseChargeKind.IMPORT_OF_SERVICES,
            ReverseChargeKind.NONE,
        }
        if is_foreign_rcm:
            cur = (draft.currency or "INR").strip().upper() or "INR"
            amount_text = str(_q(draft.usd_amount))
            currency_label = f"{cur} {amount_text}"
            fx_q = _q_fx(draft.fx_rate)
            rcm_tax = _q(res.rcm_igst_payable)
            base_payload: dict[str, object] = {
                **common_bill_meta,
                "bill_id": stored.bill_id,
                "vendor_name": vendor,
                "invoice_no": draft.invoice_no,
                "usd_amount": amount_text,
                "fx_rate_source": draft.fx_rate_source,
                "fx_rate_date": (
                    draft.fx_rate_date.isoformat() if draft.fx_rate_date else ""
                ),
                **payload_extras,
            }
            unsupported_exc = _bill_exception(res, "UNSUPPORTED_CURRENCY")
            fx_needed_exc = _bill_exception(res, "FX_RATE_NEEDED")
            fx_diff_exc = _bill_exception(res, "FX_RATE_DIFFERENCE")
            if unsupported_exc is not None:
                title = f"Type the rupee amount of the {vendor} bill"
                reason = (
                    unsupported_exc.narration.strip()
                    or "This bill is in another currency. Type the rupee amount you paid."
                )
                action_kind = "edit_bill"
                action_label = "Fix this bill"
                impact: Decimal | None = None
                impact_label = currency_label
                payload = base_payload
            elif fx_needed_exc is not None and draft.invoice_date is None:
                title = f"Type the invoice date of the {vendor} bill"
                reason = (
                    fx_needed_exc.narration.strip()
                    or f"Type the invoice date first. Lemon then looks up the {cur} rate."
                )
                action_kind = "edit_bill"
                action_label = "Fix this bill"
                impact = None
                impact_label = currency_label
                payload = base_payload
            elif fx_needed_exc is not None:
                title = f"Type the {cur} rate for the {vendor} bill"
                reason = (
                    fx_needed_exc.narration.strip()
                    or (
                        f"Lemon could not look up the {cur} rate. "
                        "Type the rupee rate from your card statement."
                    )
                )
                action_kind = "fix_bill_field"
                action_label = "Save the rate"
                impact = None
                impact_label = currency_label
                payload = {
                    **base_payload,
                    "missing_field": "fx_rate",
                    "field_label": f"1 {cur} in rupees",
                    "current_value": "",
                }
            elif fx_diff_exc is not None:
                title = f"Choose the {cur} rate for the {vendor} bill"
                reason = fx_diff_exc.narration.strip()
                action_kind = "fix_bill_field"
                action_label = "Confirm rate & save"
                if rcm_tax > ZERO:
                    impact = rcm_tax
                    impact_label = f"{_fmt_inr(rcm_tax)} GST to pay and claim back"
                else:
                    impact = None
                    impact_label = currency_label
                payload = {
                    **base_payload,
                    "missing_field": "fx_rate",
                    "field_label": f"1 {cur} in rupees",
                    "current_value": format_fx_rate(fx_q),
                }
            else:
                title = f"Confirm the {cur} rate for the {vendor} bill"
                required_exc = _bill_exception(res, "FOREIGN_SAAS_RCM_REQUIRED")
                if required_exc is not None and required_exc.narration.strip():
                    reason = required_exc.narration.strip()
                else:
                    reason = "This bill is from outside India. Confirm the exchange rate."
                action_kind = "fix_bill_field"
                action_label = "Confirm rate & save"
                if rcm_tax > ZERO:
                    impact = rcm_tax
                    impact_label = f"{_fmt_inr(rcm_tax)} GST to pay and claim back"
                else:
                    impact = None
                    impact_label = currency_label
                payload = {
                    **base_payload,
                    "missing_field": "fx_rate",
                    "field_label": f"1 {cur} in rupees",
                    "current_value": format_fx_rate(fx_q),
                }
            items.append(
                FounderInboxItem(
                    id=f"bill-{stored.bill_id}",
                    category=FounderInboxCategory.APPROVAL,
                    urgency=FounderInboxUrgency.HIGH,
                    title=title,
                    plain_reason=reason,
                    rupee_impact=impact,
                    rupee_impact_label=impact_label,
                    action_kind=action_kind,
                    action_label=action_label,
                    action_payload=payload,
                    ca_technical_details=_foreign_ca_details(
                        stored, res, draft, cur
                    ),
                )
            )
            continue

        zero_total_exc = _bill_exception(res, "ZERO_OR_NEGATIVE_TOTAL")
        if zero_total_exc is not None:
            items.append(
                FounderInboxItem(
                    id=f"bill-{stored.bill_id}",
                    category=FounderInboxCategory.APPROVAL,
                    urgency=FounderInboxUrgency.HIGH,
                    title=f"Type the total of the {vendor} bill",
                    plain_reason=(
                        zero_total_exc.narration.strip()
                        or "Lemon could not find the total on this bill. Type it in."
                    ),
                    rupee_impact=None,
                    rupee_impact_label="Needs your confirmation",
                    action_kind="edit_bill",
                    action_label="Fix this bill",
                    action_payload={
                        **common_bill_meta,
                        "bill_id": stored.bill_id,
                        "vendor_name": vendor,
                        "invoice_no": draft.invoice_no,
                        **payload_extras,
                    },
                    ca_technical_details=(
                        f"Bill {stored.bill_id} ({draft.invoice_no or 'No Inv'}) | "
                        f"ZERO_OR_NEGATIVE_TOTAL | Vendor GSTIN: "
                        f"{draft.vendor_gstin or 'None'}"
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
        elif codes & _GST_NUMBER_CODES:
            special_title = f"Check the supplier GST number on {vendor}"
            primary_codes = _GST_NUMBER_CODES
        elif "BILL_ARITHMETIC_MISMATCH" in codes:
            special_title = f"Amounts do not add up on {vendor}"
            primary_codes = frozenset({"BILL_ARITHMETIC_MISMATCH"})
        elif "FUTURE_INVOICE_DATE" in codes:
            special_title = f"Check the date on {vendor}"
            primary_codes = frozenset({"FUTURE_INVOICE_DATE"})
        elif (
            "TAX_CLASSIFICATION_NEEDS_REVIEW" in codes
            and draft.tax_classifier_reason == SELL_OR_USE_QUESTION
        ):
            special_title = f"What did you buy from {vendor}?"
            primary_codes = frozenset({"TAX_CLASSIFICATION_NEEDS_REVIEW"})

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
                    urgency=FounderInboxUrgency.HIGH,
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
                urgency=FounderInboxUrgency.HIGH,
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

    # Say first why AI did not read a waiting bill (budget used up, key refused, ...), or that
    # Lemon used a GST number it knew.
    ai_notes = {
        f"bill-{b.bill_id}": note
        for b in ws.pending_bills
        if (note := " ".join(filter(None, (b.draft.ai_note, number_note(b.draft)))))
    }
    items = [
        item.model_copy(update={"plain_reason": f"{ai_notes[item.id]} {item.plain_reason}"})
        if item.id in ai_notes and ai_notes[item.id] not in item.plain_reason
        else item
        for item in items
    ]

    items = [
        item.model_copy(update={"action_payload": {**item.action_payload, "question_key": key}})
        if (key := question_key(item))
        else item
        for item in items
    ]

    # 2. Sales and marketplace problems: return cards by month, then money cards over all months
    sales = ws.latest_sales_recon
    if sales_months is None:
        sales_list: list[WorkspaceSalesMonth] = (
            []
            if sales is None
            else [
                WorkspaceSalesMonth(
                    return_period=sales.return_period or ws.active_return_period,
                    exceptions=sales.exceptions,
                    cod_pending_total=sales.cod_pending_total,
                    weight_discrepancy_total=sales.weight_discrepancy_total,
                )
            ]
        )
    else:
        sales_list = list(sales_months)
    prior_turnover = _q(ws.brand_profile.prior_fy_turnover_inr)
    sales_cards = [
        card
        for month in sales_list
        for card in sales_month_cards(month, prior_turnover=prior_turnover)
    ]
    sales_cards.extend(sales_money_cards(sales_list))
    several_months = len({period for card in sales_cards for period in _card_months(card)}) > 1
    for card in sales_cards:
        card_months = _card_months(card)
        if several_months and len(card_months) == 1:
            title = f"{card.title} ({month_label(card_months[0])})"
            card = card.model_copy(update={"title": title})
        items.append(card)
    date_cards = _date_cards(g2b_list, ws.verified_bills)
    items.extend(date_cards.values())
    items.extend(_late_bill_cards(g2b_list, date_asked=date_cards))
    if not ws.active_return_period:  # one month alone does not show what was asked this week
        to_compare = bill_to_compare(
            (*ws.verified_bills, *ws.pending_bills), today=as_of or default_today_ist()
        )
        if to_compare is not None and to_compare.bill_id not in date_cards:
            items.append(_compare_card(to_compare))

    # 2b. GSTR-2B supplier typo near-match suggestions -> 1-click "Are these the same invoice?"
    near_matches = [
        (check, sug)
        for check in g2b_list
        for sug in check.near_match_suggestions
    ]
    near_match_books_keys: set[tuple[str, str]] = set()
    for idx, (check, sug) in enumerate(near_matches, start=1):
        supplier_label = sug.supplier_name or sug.supplier_gstin
        near_match_books_keys.add(
            (sug.supplier_gstin.strip().upper(), _norm_relaxed_inv(sug.books_invoice_no))
        )
        items.append(
            FounderInboxItem(
                id=f"g2b-near-{check.return_period}-{idx}-{sug.books_invoice_no}",
                category=FounderInboxCategory.APPROVAL,
                urgency=FounderInboxUrgency.HIGH,
                title="Are these the same invoice?",
                plain_reason=(
                    f"{supplier_label} filed invoice {sug.gstr2b_invoice_no} on the GST portal. "
                    f"Your bill says {sug.books_invoice_no}, and the totals "
                    + (
                        f"differ by {_fmt_inr(sug.total_diff)}."
                        if sug.total_diff > ZERO
                        else "are the same."
                    )
                    + " Compare the number on the bill before you say yes."
                ),
                rupee_impact=_q(sug.gstr2b_tax),
                rupee_impact_label=f"Unlocks {_fmt_inr(sug.gstr2b_tax)} credit",
                action_kind="confirm_gstr2b_near_match",
                action_label="Yes, same invoice",
                action_payload={
                    "supplier_gstin": sug.supplier_gstin,
                    "supplier_name": supplier_label,
                    "books_invoice_no": sug.books_invoice_no,
                    "gstr2b_invoice_no": sug.gstr2b_invoice_no,
                    "books_invoice_date": sug.books_invoice_date.isoformat() if sug.books_invoice_date else "",
                    "gstr2b_invoice_date": sug.gstr2b_invoice_date.isoformat() if sug.gstr2b_invoice_date else "",
                    "books_tax": str(_q(sug.books_tax)),
                    "gstr2b_tax": str(_q(sug.gstr2b_tax)),
                    "probability": str(sug.probability),
                    "reason": sug.reason,
                    "return_period": check.return_period,
                },
                ca_technical_details=(
                    f"GSTR-2B near-match ({check.return_period}) | GSTIN: {sug.supplier_gstin} | "
                    f"Books: {sug.books_invoice_no} vs Portal: {sug.gstr2b_invoice_no} | "
                    f"Confidence: {sug.probability} | {sug.reason}"
                ),
            )
        )

    # 3. GSTR-2B supplier nudges -> 1-click WhatsApp + Email reminders with nudge tracking
    # Skip contradictory "not uploaded" nudge while an active typo near-match card is open;
    # dismissing the near-match immediately restores the supplier nudge.
    nudge_logs_by_key: dict[tuple[str, str], list[VendorNudgeLogRecord]] = {}
    for nlog in nudge_logs:
        skey = nlog.vendor_gstin.strip().upper() or nlog.vendor_name.strip().lower()
        ikey = (skey, _norm_relaxed_inv(nlog.invoice_no))
        nudge_logs_by_key.setdefault(ikey, []).append(nlog)
    active_today = as_of or default_today_ist()

    reminders = [
        (check, nudge)
        for check in g2b_list
        for nudge in check.whatsapp_nudges
        if (nudge.vendor_gstin.strip().upper(), _norm_relaxed_inv(nudge.invoice_no))
        not in near_match_books_keys
    ]
    for idx, (check, nudge) in enumerate(reminders, start=1):
        dated = f" of {_day(nudge.invoice_date)}" if nudge.invoice_date else ""
        skey = nudge.vendor_gstin.strip().upper() or nudge.vendor_name.strip().lower()
        inv_logs = sorted(
            nudge_logs_by_key.get((skey, _norm_relaxed_inv(nudge.invoice_no)), []),
            key=lambda r: r.nudged_at,
            reverse=True,
        )
        nudge_count = len(inv_logs)
        last_nudged_at = inv_logs[0].nudged_at if inv_logs else ""
        last_channel = inv_logs[0].channel.value if inv_logs else ""
        nudge_status = nudge_status_for(last_nudged_at, active_today)
        nudged_day = india_day(last_nudged_at)
        nudged_text = (
            f"by {'email' if last_channel == 'email' else 'WhatsApp'} on {_day(nudged_day)}"
            if nudged_day is not None
            else "already"
        )

        email_subj, email_body, mailto_url = build_invoice_email_template(
            vendor_name=nudge.vendor_name,
            invoice_no=nudge.invoice_no,
            invoice_date=nudge.invoice_date,
            stuck_itc=_q(nudge.stuck_itc),
            brand_name=ws.brand_profile.brand_name,
            brand_gstin=ws.brand_profile.brand_gstin,
            issue_status=nudge.issue_status.value,
        )
        nudge_note = {
            "nudged": f" You reminded them {nudged_text}.",
            "needs_followup": f" You last reminded them {nudged_text}. Time to ask again.",
        }.get(nudge_status, "")
        items.append(
            FounderInboxItem(
                id=f"nudge-{idx}-{nudge.invoice_no}",
                category=FounderInboxCategory.MONEY_RECOVERY,
                urgency=(
                    FounderInboxUrgency.NORMAL
                    if nudge_status == "nudged"
                    else FounderInboxUrgency.HIGH
                ),
                title=f"{nudge.vendor_name} hasn't uploaded your bill",
                plain_reason=(
                    f"Your supplier hasn't reported invoice {nudge.invoice_no}{dated} to the GST "
                    "portal yet. "
                    f"Send them a quick WhatsApp message so you don't lose {_fmt_inr(nudge.stuck_itc)}."
                    f"{nudge_note}"
                ),
                rupee_impact=_q(nudge.stuck_itc),
                rupee_impact_label=(
                    f"{_fmt_inr(nudge.stuck_itc)} credit · nudged"
                    if nudge_status == "nudged"
                    else f"{_fmt_inr(nudge.stuck_itc)} credit at risk"
                ),
                action_kind="copy_whatsapp",
                action_label="Copy WhatsApp reminder",
                action_payload={
                    "vendor_name": nudge.vendor_name,
                    "vendor_gstin": nudge.vendor_gstin,
                    "invoice_no": nudge.invoice_no,
                    "return_period": check.return_period,
                    "stuck_itc": str(_q(nudge.stuck_itc)),
                    "whatsapp_text": nudge.whatsapp_message,
                    "wa_me_url": nudge.wa_me_url,
                    "email_subject": email_subj,
                    "email_body": email_body,
                    "mailto_url": mailto_url,
                    "nudge_status": nudge_status,
                    "nudge_count": nudge_count,
                    "last_nudged_at": last_nudged_at,
                    "last_channel": last_channel,
                },
                ca_technical_details=(
                    f"Supplier GSTIN: {nudge.vendor_gstin} | Invoice {nudge.invoice_no} | "
                    f"Status: {nudge.issue_status.value} | GSTR-2B period: {check.return_period}"
                ),
            )
        )

    # 4. Entity-aware upcoming deadlines (quietly hidden until brand is onboarded)
    if not needs_onboarding:
        active_date = as_of or default_today_ist()
        has_rcm = _workspace_has_rcm(ws)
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
                "today"
                if dl.days_remaining == 0
                else (
                    "tomorrow"
                    if dl.days_remaining == 1
                    else f"in {dl.days_remaining} days"
                )
            )
            target_action, action_label = _DEADLINE_PAGES.get(
                dl.category, ("open_compliance", "See your due dates")
            )
            gstin_lbl = profile.brand_gstin.strip() or "Unregistered"
            form_u = dl.form_code.upper()
            if "ADVANCE" in form_u or "advance income tax" in dl.title.lower():
                clean_action = (
                    "Pay it only if you expect ₹10,000 or more income tax for this year. "
                    "Skip it if you expect less."
                )
            elif "GSTR-1" in form_u:
                clean_action = (
                    "Review this month's sales invoices and credit notes in Monthly Filing before submitting."
                )
            elif "GSTR-3B" in form_u:
                clean_action = (
                    "Review your GST summary, pay the reverse-charge GST in cash, and file your monthly GSTR-3B."
                    if has_rcm
                    else "Review your sales tax and purchase credits in Monthly Filing, then pay any net GST due."
                )
            elif "IMS" in form_u:
                clean_action = (
                    "Accept, hold, or reject supplier bills in Monthly Filing "
                    "before the 14th so only valid tax credits flow into your return."
                )
            else:
                base_action = re.sub(r"\s+in\s+F\d+\b", "", dl.plain_english_action)
                clean_action = re.sub(r"\s{2,}", " ", base_action).strip()

            items.append(
                FounderInboxItem(
                    id=f"deadline-{dl.deadline_id}",
                    category=FounderInboxCategory.DEADLINE,
                    urgency=(
                        FounderInboxUrgency.HIGH if urgent else FounderInboxUrgency.NORMAL
                    ),
                    title=dl.title,
                    plain_reason=clean_action,
                    rupee_impact=None,
                    rupee_impact_label=f"{dl.due_date:%d %b %Y}, {days_txt}",
                    action_kind=target_action,
                    action_label=action_label,
                    action_payload={
                        "due_date": dl.due_date.isoformat(),
                        "return_period": dl.return_period,
                        "brand_name": profile.brand_name,
                        "entity_type": profile.entity_type.value,
                    },
                    ca_technical_details=(
                        f"{profile.brand_name} ({profile.entity_type.value}, GSTIN {gstin_lbl}, {profile.brand_state}) | "
                        f"{dl.form_code} | {dl.law_reference} | {dl.penalty_or_interest_note}"
                    ),
                )
            )

    # What is due in the next days comes first, then what needs an answer, then the rest.
    items.sort(key=_inbox_rank)

    # Monthly snapshot in plain numbers
    money_in = _q(sales.bank_received_total) if sales is not None else ZERO
    g2b = ws.latest_gstr2b_recon
    if g2b is not None:
        safe_credit = _q(
            g2b.safe_claimable_itc_table_4a5
            + g2b.rcm_itc_table_4a3
            + g2b.rcm_itc_table_4a2
        )
    else:
        # Without the GST credit file only the GST you pay yourself comes back.
        safe_credit = _q(
            sum(
                (
                    bill.result.eligible_goods_itc + bill.result.eligible_services_itc
                    for bill in ws.verified_bills
                    if bill.result.is_rcm
                ),
                ZERO,
            )
        )

    at_risk_2b = sum((month.at_risk_itc_missing_or_mismatch for month in g2b_list), ZERO)
    money_at_risk = _q(at_risk_2b + sales_risk(sales_list))

    # "Is this bill right?" waits for a quiet moment, so it never counts as something to do.
    optional_count = sum(bool(it.action_payload.get("is_optional")) for it in items)
    action_items_count = (
        sum(1 for it in items if it.category != FounderInboxCategory.DEADLINE) - optional_count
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
    elif action_items_count == 0 and len(items) == optional_count:
        headline = "You're all caught up"
        subline = "Your books are balanced and nothing needs your attention right now."
    elif action_items_count == 0:
        headline = "Your books look clean"
        subline = f"Just {len(items) - optional_count} upcoming date(s) to keep on your radar."
    else:
        plural = "" if action_items_count == 1 else "s"
        headline = f"{action_items_count} quick thing{plural} to check"
        subline = (
            "Open an item to check it and clear it."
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
