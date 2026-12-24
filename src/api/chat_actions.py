"""Actionable Ask Lemon chat planner (preview-first with 1-click confirmation).

Never mutates SQLite books, creates invoices, or sends messages on raw prompt text alone.
All state changes execute only when the founder clicks the explicit 1-click confirm button
inside chat.

Architecture note: Lives in ``src/api/`` (NOT ``src/ai/``) so neuro-symbolic separation holds:
``src/ai/`` never imports ``src.engine`` or ``src.db``.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from src.db.store import WorkspaceStore
from src.engine.gst import (
    GST_STATE_PREFIX_MAP,
    _q,
    compute_d2c_gst,
    format_inr,
    search_hsn_catalog,
    validate_gstin,
)
from src.engine.hsn_words import match_hsn_products, rate_label
from src.engine.purchase_bills import is_clean_bill_for_bulk_approval
from src.engine.vendor_reminders import build_batch_vendor_reminders, india_day
from src.ingest.shopify_csv import INDIAN_STATE_CODES
from src.schema import (
    FounderAssistResponse,
    HSNEntry,
    MultiSlabCheckRequest,
    MultiSlabItemInput,
    SafeEndState,
    StoredPurchaseBill,
    WorkspaceStateResponse,
)

ZERO = Decimal("0.00")
_IST = ZoneInfo("Asia/Kolkata")

_POLITE_ACTION_PREFIX_RE = re.compile(
    r"^\s*(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?)",
    re.IGNORECASE,
)
_QUESTION_START_RE = re.compile(
    r"^\s*(?:what|which|who|when|where|why|how|should|can|could|would|do|did|is|are|have|will)\b",
    re.IGNORECASE,
)
_APPROVE_ACTION_RE = re.compile(
    r"\b(?:approve|accept|verify|confirm|mark)\b.*\b(?:bills?|clean|pending)\b"
    r"|\bclean\s+bills?\b.*\b(?:approve|verify|accept)\b",
    re.IGNORECASE,
)
_CREATE_INVOICE_RE = re.compile(
    r"\b(?:create|make|generate|issue|draft|prepare|build)\s+(?:a\s+|an\s+|new\s+)?(?:(?:gst|tax|b2b|b2c|sales)\s+){0,2}invoice\b",
    re.IGNORECASE,
)
_WHATSAPP_REMINDER_RE = re.compile(
    r"\b(?:prepare|draft|write|send|create|make|generate|ready|show|get|open)\b.*\b(?:whatsapp|reminders?|nudges?|follow[- ]?ups?)\b"
    r"|\bwhatsapp\s+(?:reminders?|nudges?|messages?)\b",
    re.IGNORECASE,
)
_DEADLINE_WORDS_RE = re.compile(
    r"\b(?:deadlines?|due\s+dates?|filing|returns?|gstr\S*|tds|calendar)\b", re.IGNORECASE
)
_SUPPLIER_WORDS_RE = re.compile(r"\b(?:suppliers?|vendors?|whatsapp|nudges?)\b", re.IGNORECASE)
_GSTIN_RE = re.compile(r"\b([0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z])\b")

_STATE_NAME_TO_CODE: dict[str, str] = {
    **{name.lower(): code for name, code in INDIAN_STATE_CODES.items() if len(name) > 2},
    "mumbai": "MH",
    "pune": "MH",
    "bengaluru": "KA",
    "bangalore": "KA",
    "chennai": "TN",
    "hyderabad": "TS",
    "kolkata": "WB",
    "ahmedabad": "GJ",
    "jaipur": "RJ",
}
_STATE_CODES = frozenset(INDIAN_STATE_CODES.values())


def _bill_is_today(bill: StoredPurchaseBill, today: date) -> bool:
    """Added today or dated today, by the calendar in India.

    updated_at moves whenever any bill is saved, so it only counts for old bills that were
    stored without the day they came in.
    """
    came_in = bill.draft.received_on or india_day(bill.updated_at)
    return today in (came_in, bill.draft.invoice_date)


def _bills(count: int, kind: str = "") -> str:
    return f"{count} {kind}{'bill' if count == 1 else 'bills'}"


def _plan_approve_clean_bills(
    clean_q: str,
    *,
    ws: WorkspaceStateResponse,
    today: date,
) -> FounderAssistResponse:
    q_lower = clean_q.lower()
    today_only = bool(re.search(r"\b(?:from\s+)?today(?:'s)?\b", q_lower))
    count_match = re.search(
        r"\b(?:the\s+|first\s+|top\s+)?(\d{1,3})\s+(?:clean|pending|safe|verified|good)?\s*bills?\b",
        q_lower,
    )
    requested_limit = int(count_match.group(1)) if count_match else None

    brand_state = ws.brand_profile.brand_state
    brand_gstin = ws.brand_profile.brand_gstin

    scoped_bills = [
        b for b in ws.pending_bills if (not today_only or _bill_is_today(b, today))
    ]
    used_fallback_all_pending = False
    if today_only and not scoped_bills and ws.pending_bills:
        scoped_bills = list(ws.pending_bills)
        used_fallback_all_pending = True

    clean_bills: list[StoredPurchaseBill] = []
    held_bills: list[dict[str, str]] = []
    for b in scoped_bills:
        ok, reason = is_clean_bill_for_bulk_approval(
            b.draft,
            b.result,
            brand_state=brand_state,
            brand_gstin=brand_gstin,
            booking_date=today,
        )
        if ok:
            clean_bills.append(b)
        else:
            held_bills.append(
                {
                    "bill_id": b.bill_id,
                    "vendor_name": b.result.vendor_name or b.draft.vendor_name or b.bill_id,
                    "invoice_no": b.draft.invoice_no or "-",
                    "total_amount": str(_q(b.result.total_amount)),
                    "reason": reason,
                }
            )

    selected = clean_bills[:requested_limit] if requested_limit else clean_bills
    selected_ids = [b.bill_id for b in selected]
    selected_total = sum((_q(b.result.total_amount) for b in selected), ZERO)

    if not ws.pending_bills:
        reply = "No bills are waiting for your approval."
    elif not selected:
        reply = (
            f"{_bills(len(scoped_bills))} waiting, and each one has a question to answer in To-Do "
            "first, so there is nothing to approve in one go."
        )
    else:
        day_note = (
            " (no bills came in today, so these are the other clean ones)"
            if used_fallback_all_pending
            else (" from today" if today_only else "")
        )
        held_note = (
            f" {_bills(len(held_bills))} with a question will stay in To-Do."
            if held_bills
            else ""
        )
        if requested_limit and requested_limit > len(selected):
            day_note += f" (you asked for {requested_limit})"
        reply = (
            f"Ready to approve {_bills(len(selected), 'clean ')}{day_note}, "
            f"{format_inr(selected_total)} in total.{held_note} Nothing changes until you confirm below."
        )

    return FounderAssistResponse(
        safe_end_state=SafeEndState.AUTO_VERIFIED if selected else SafeEndState.NEEDS_REVIEW,
        reply=reply,
        mode="deterministic_action_preview",
        card_type="action_approve_bills",
        card_data={
            "action_kind": "approve_clean_bills",
            "today_only": today_only,
            "used_fallback_all_pending": used_fallback_all_pending,
            "requested_limit": requested_limit,
            "total_clean_available": len(clean_bills),
            "bill_ids": selected_ids,
            "total_amount": str(_q(selected_total)),
            "clean_items": [
                {
                    "bill_id": b.bill_id,
                    "vendor_name": b.result.vendor_name or b.draft.vendor_name or b.bill_id,
                    "invoice_no": b.draft.invoice_no or "-",
                    "invoice_date": b.draft.invoice_date.isoformat() if b.draft.invoice_date else "",
                    "total_amount": str(_q(b.result.total_amount)),
                }
                for b in selected
            ],
            "held_items": held_bills[:10],
        },
        ca_details=(
            "Preview-only check via is_clean_bill_for_bulk_approval: rejects blocked bills, "
            "Sec 17(5), RCM, missing fields, or low extraction confidence."
        ),
        suggested_followups=(
            "What needs my approval right now?",
            "Prepare WhatsApp reminders for all unpaid suppliers",
        ),
        pending_approval_count=ws.pending_approval_count,
    )


def _extract_invoice_fields(clean_q: str, *, default_state: str) -> dict[str, Any]:
    gstin_m = _GSTIN_RE.search(clean_q.upper())
    buyer_gstin = gstin_m.group(1) if gstin_m else ""
    buyer_state = default_state
    state_assumed = True
    if buyer_gstin:
        prefix_state = GST_STATE_PREFIX_MAP.get(buyer_gstin[:2])
        if prefix_state is not None and prefix_state[0] in _STATE_CODES:
            buyer_state = prefix_state[0]
            state_assumed = False

    q_lower = clean_q.lower()
    for state_name, code in sorted(_STATE_NAME_TO_CODE.items(), key=lambda kv: -len(kv[0])):
        if re.search(rf"\b{re.escape(state_name)}\b", q_lower):
            buyer_state = code
            state_assumed = False
            break
    else:
        st_m = re.search(r"\bstate\s+(?:is\s+)?([A-Z]{2})\b", clean_q.upper())
        if st_m and st_m.group(1) in INDIAN_STATE_CODES:
            buyer_state = INDIAN_STATE_CODES[st_m.group(1)]
            state_assumed = False

    # Unit price
    unit_price = ZERO
    price_m = re.search(
        r"(?:at|@)\s*(?:₹|rs\.?|inr)?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
        clean_q,
        re.IGNORECASE,
    )
    if not price_m:
        price_m = re.search(
            r"(?:₹|rs\.?)\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
            clean_q,
            re.IGNORECASE,
        )
    if price_m:
        try:
            unit_price = _q(Decimal(price_m.group(1).replace(",", "")))
        except InvalidOperation:
            unit_price = ZERO

    # Quantity & product description
    qty = Decimal("1")
    product_text = ""
    qty_prod_m = re.search(
        r"\b(?:for|with|of)\s+(\d+(?:\.\d{1,3})?)\s+(?:pcs?|pieces?|units?|nos?|x)?\s*"
        r"([a-zA-Z0-9][a-zA-Z0-9\s/-]{1,60}?)"
        r"(?=\s+(?:at|@|₹|rs\.?|in\s+|gstin\b|state\b)|$)",
        clean_q,
        re.IGNORECASE,
    )
    if not qty_prod_m:
        qty_prod_m = re.search(
            r"\b(\d+(?:\.\d{1,3})?)\s+(?:pcs?|pieces?|units?|nos?|x)?\s*"
            r"([a-zA-Z0-9][a-zA-Z0-9\s/-]{1,60}?)"
            r"(?=\s+(?:at|@|₹|rs\.?))",
            clean_q,
            re.IGNORECASE,
        )
    if qty_prod_m:
        try:
            qty = Decimal(qty_prod_m.group(1))
        except InvalidOperation:
            qty = Decimal("1")
        product_text = " ".join(qty_prod_m.group(2).split()).strip(" .,-")

    # Buyer name
    buyer_name = ""
    buyer_m = re.search(
        r"\binvoice\s+(?:for|to)\s+(.+?)(?=\s+(?:for\s+\d|:\s*\d|at\s+(?:₹|rs\.?|inr|\d)|@|gstin\b|state\b)|$)",
        clean_q,
        re.IGNORECASE,
    )
    if buyer_m:
        raw_buyer = buyer_m.group(1).strip(" .,-:?")
        for state_name in sorted(_STATE_NAME_TO_CODE, key=len, reverse=True):
            raw_buyer = re.sub(
                rf"\s+(?:in|from)\s+{re.escape(state_name)}$",
                "",
                raw_buyer,
                flags=re.I,
            ).strip()
        if not re.match(r"^\d", raw_buyer):
            buyer_name = raw_buyer[:120]
    if not buyer_name and price_m:
        tail = clean_q[price_m.end():]
        rev_m = re.search(
            r"\b(?:for|to)\s+([A-Za-z][A-Za-z0-9 &.'-]{1,80}?)(?=\s+(?:gstin\b|state\b)|[.?]|$)",
            tail,
            re.IGNORECASE,
        )
        if rev_m:
            raw_rev = rev_m.group(1).strip(" .,-:?")
            for state_name in sorted(_STATE_NAME_TO_CODE, key=len, reverse=True):
                raw_rev = re.sub(
                    rf"\s+(?:in|from)\s+{re.escape(state_name)}$",
                    "",
                    raw_rev,
                    flags=re.I,
                ).strip()
            buyer_name = raw_rev[:120]

    return {
        "buyer_name": buyer_name,
        "buyer_gstin": buyer_gstin,
        "buyer_state": buyer_state,
        "state_assumed": state_assumed,
        "qty": qty,
        "product_text": product_text,
        "unit_price": unit_price,
    }


def _default_invoice_no(today: date) -> str:
    start_yy = today.year % 100 if today.month >= 4 else (today.year - 1) % 100
    end_yy = (start_yy + 1) % 100
    return f"INV/{start_yy:02d}{end_yy:02d}/001"


def _plan_create_invoice(
    clean_q: str,
    *,
    store: WorkspaceStore,
    ws: WorkspaceStateResponse,
    today: date,
) -> FounderAssistResponse:
    profile = ws.brand_profile
    fields = _extract_invoice_fields(clean_q, default_state=profile.brand_state)
    product_query = str(fields["product_text"] or clean_q)
    matches, question_prompt = match_hsn_products(product_query, search_hsn_catalog())
    if not matches and product_query:
        matches = search_hsn_catalog(product_query)[:5]

    chosen: HSNEntry | None = matches[0] if matches else None
    overrides = store.list_sku_hsn_overrides(company_id=ws.active_company_id)
    hsn_code = chosen.code if chosen is not None else ""
    hsn_desc = chosen.description if chosen is not None else ""
    if not hsn_code and product_query:
        q_norm = product_query.lower()
        for ov in overrides:
            if q_norm in ov.description.lower() or q_norm in ov.sku.lower():
                hsn_code = ov.hsn_code
                hsn_desc = ov.description or ov.sku
                break

    qty: Decimal = fields["qty"]
    unit_price: Decimal = fields["unit_price"]
    seller_gstin = profile.brand_gstin.strip()
    missing_seller_gstin = not seller_gstin
    buyer_gstin = str(fields["buyer_gstin"] or "")
    buyer_gstin_valid = (not buyer_gstin) or bool(validate_gstin(buyer_gstin).valid)

    preview_totals: dict[str, str] = {
        "taxable_total": "0.00",
        "tax_total": "0.00",
        "cgst": "0.00",
        "sgst": "0.00",
        "igst": "0.00",
        "grand_total": "0.00",
        "gst_rate_pct": "",
        "supply_type": "",
    }
    calc_warning = ""
    if hsn_code and unit_price > ZERO and qty > ZERO:
        if qty > Decimal("1000000") or unit_price > Decimal("1000000000") or _q(qty * unit_price) > Decimal("100000000000"):
            calc_warning = (
                "Check the quantity and unit price — enter realistic positive rupee amounts below."
            )
        else:
            try:
                gst_res = compute_d2c_gst(
                    MultiSlabCheckRequest(
                        seller_state=profile.brand_state,
                        buyer_state=str(fields["buyer_state"]),
                        aato_inr=profile.prior_fy_turnover_inr,
                        items=[
                            MultiSlabItemInput(
                                sku="",
                                description=product_query,
                                hsn_code=hsn_code,
                                quantity=qty,
                                mrp_inclusive=unit_price,
                                discount_amount=ZERO,
                            )
                        ],
                    )
                )
                if gst_res.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
                    calc_warning = (
                        gst_res.exceptions[0].narration
                        if gst_res.exceptions
                        else "Check the quantity and unit price — enter realistic positive rupee amounts below."
                    )
                else:
                    first_item = gst_res.items[0] if gst_res.items else None
                    pct_text = (
                        str((first_item.gst_rate * Decimal("100")).normalize())
                        if first_item is not None
                        else ""
                    )
                    preview_totals = {
                        "taxable_total": str(_q(gst_res.total_taxable)),
                        "tax_total": str(_q(gst_res.total_tax)),
                        "cgst": str(_q(gst_res.total_cgst)),
                        "sgst": str(_q(gst_res.total_sgst)),
                        "igst": str(_q(gst_res.total_igst)),
                        "grand_total": str(_q(gst_res.total_paid)),
                        "gst_rate_pct": pct_text,
                        "supply_type": gst_res.supply_type.value,
                    }
            except (ValidationError, ValueError):
                calc_warning = (
                    "Check the quantity and unit price — enter realistic positive rupee amounts below."
                )

    needs_buyer_address = bool(buyer_gstin) or (
        Decimal(preview_totals["grand_total"]) >= Decimal("50000.00")
    )
    inv_no = _default_invoice_no(today)
    ready_to_preview = (
        not missing_seller_gstin
        and not calc_warning
        and bool(fields["buyer_name"])
        and bool(hsn_code)
        and unit_price > ZERO
        and qty > ZERO
        and buyer_gstin_valid
    )

    if missing_seller_gstin:
        reply = "Add your business GST number in Setup first, then I can prepare this GST tax invoice for you to confirm."
    elif calc_warning:
        reply = f"Started an invoice draft for {fields['buyer_name'] or 'your customer'}. {calc_warning}"
    elif ready_to_preview:
        rate_desc = f"{preview_totals['gst_rate_pct']}% GST" if preview_totals["gst_rate_pct"] else (rate_label(chosen) if chosen else "GST checked")
        reply = (
            f"Prepared a draft tax invoice for {fields['buyer_name']}: "
            f"{format(qty.normalize(), 'f')} × {str(fields['product_text'] or hsn_desc)} at {format_inr(unit_price)} each "
            f"(HSN {hsn_code}, {rate_desc}, Total {format_inr(Decimal(preview_totals['grand_total']))}). "
            + (
                "You did not name the customer's state, so this uses your own. Change it below if "
                "they are elsewhere. "
                if fields["state_assumed"]
                else ""
            )
            + "Check the details below, then make the invoice."
        )
    else:
        reply = (
            f"Started an invoice draft for {fields['buyer_name'] or 'your customer'}. "
            + (question_prompt or "Fill in what is missing below, then make the invoice.")
        )

    return FounderAssistResponse(
        safe_end_state=SafeEndState.AUTO_VERIFIED if ready_to_preview else SafeEndState.NEEDS_REVIEW,
        reply=reply,
        mode="deterministic_action_preview",
        card_type="action_create_invoice",
        card_data={
            "action_kind": "create_invoice",
            "ready_to_preview": ready_to_preview,
            "missing_business_gstin": missing_seller_gstin,
            "invoice_no": inv_no,
            "invoice_date": today.isoformat(),
            "seller_name": profile.brand_name,
            "seller_gstin": seller_gstin,
            "seller_state": profile.brand_state,
            "aato_inr": str(_q(profile.prior_fy_turnover_inr)),
            "buyer_name": str(fields["buyer_name"] or ""),
            "buyer_gstin": buyer_gstin,
            "buyer_state": str(fields["buyer_state"]),
            "state_assumed": bool(fields["state_assumed"]),
            "needs_buyer_address": needs_buyer_address,
            "quantity": format(qty.normalize(), "f"),
            "product_description": str(fields["product_text"] or hsn_desc or ""),
            "unit_price": str(_q(unit_price)),
            "hsn_code": hsn_code,
            "hsn_description": hsn_desc,
            "clarification": question_prompt,
            "hsn_options": [
                {
                    "code": e.code,
                    "description": e.description,
                    "rate_label": rate_label(e),
                }
                for e in matches[:5]
            ],
            **preview_totals,
        },
        ca_details=(
            "Prepares a CGST Rule 46 invoice preview using verified Notification 09/2025-CT(R) HSN "
            "slabs; generated only when confirmed."
        ),
        suggested_followups=(
            "What needs my approval right now?",
            "Approve all clean bills",
        ),
        pending_approval_count=ws.pending_approval_count,
    )


def _plan_whatsapp_reminders(
    *,
    store: WorkspaceStore,
    ws: WorkspaceStateResponse,
    today: date,
) -> FounderAssistResponse:
    g2b_months = store.list_gstr2b_months(company_id=ws.active_company_id, limit=24, today=today)
    batch = build_batch_vendor_reminders(
        g2b_months,
        store.list_vendor_nudge_logs(company_id=ws.active_company_id, limit=2000),
        brand_name=ws.brand_profile.brand_name,
        brand_gstin=ws.brand_profile.brand_gstin,
        as_of=today,
    )
    to_send = [group for group in batch.suppliers if group.nudge_status != "nudged"]
    total_stuck = _q(sum((group.total_stuck_itc for group in to_send), ZERO))
    reminders = [
        {
            "vendor_name": group.vendor_name,
            "vendor_gstin": group.vendor_gstin,
            "invoice_no": ", ".join(inv.invoice_no for inv in group.invoices),
            "stuck_itc": str(group.total_stuck_itc),
            "reason": (
                "Reminded before, still not filed"
                if group.nudge_status == "needs_followup"
                else "Not in your GST credit file yet"
                if all(inv.issue_status == "missing_in_2b" for inv in group.invoices)
                else "Amounts differ from your GST credit file"
            ),
            "whatsapp_message": group.whatsapp_message,
            "whatsapp_url": group.wa_me_url,
            "return_period": group.return_periods[0] if group.return_periods else "",
            "invoices": [
                {
                    "return_period": inv.return_period,
                    "invoice_no": inv.invoice_no,
                    "stuck_itc": str(inv.stuck_itc),
                }
                for inv in group.invoices
            ],
        }
        for group in to_send
    ]

    if not g2b_months:
        reply = (
            "Lemon finds suppliers who have not filed from your GST credit file (GSTR-2B), and none "
            "is added yet. Add it in Money & Tax, Monthly Filing."
        )
    elif not batch.suppliers:
        reply = "Every supplier's bill is in your GST credit file, so nobody needs a reminder."
    elif not reminders:
        reply = (
            f"You already reminded every supplier. {format_inr(batch.total_stuck_itc_inr)} of GST "
            "credit waits for them to file. Lemon tells you when it is time to ask again."
        )
    else:
        reminded = (
            f" {batch.already_nudged_count} more you reminded in the last few days."
            if batch.already_nudged_count
            else ""
        )
        one = len(reminders) == 1
        reply = (
            f"{len(reminders)} {'reminder is' if one else 'reminders are'} ready, for "
            f"{format_inr(total_stuck)} of stuck GST credit.{reminded} Lemon sends nothing by "
            "itself: open each one in WhatsApp, or copy them all."
        )

    return FounderAssistResponse(
        safe_end_state=SafeEndState.AUTO_VERIFIED if reminders else SafeEndState.NEEDS_REVIEW,
        reply=reply,
        mode="deterministic_action_preview",
        card_type="action_whatsapp_reminders",
        card_data={
            "action_kind": "whatsapp_reminders",
            "has_gstr2b": bool(g2b_months),
            "total_count": len(reminders),
            "already_reminded_count": batch.already_nudged_count,
            "total_stuck_itc": str(_q(total_stuck)),
            "reminders": reminders,
        },
        ca_details=(
            "Generated from saved GSTR-2B supplier mismatch/missing nudges (Sec 16(2)(aa)); "
            "Lemon never sends messages automatically."
        ),
        suggested_followups=(
            "Which suppliers forgot to file?",
            "How much GST credit is stuck?",
        ),
        pending_approval_count=ws.pending_approval_count,
    )


def plan_chat_action(
    clean_q: str,
    *,
    store: WorkspaceStore,
    ws: WorkspaceStateResponse,
    today: date,
) -> FounderAssistResponse | None:
    """Detect explicit actionable commands and return a non-mutating 1-click preview response."""
    q_stripped = clean_q.strip()
    if not q_stripped:
        return None
    polite_prefix = _POLITE_ACTION_PREFIX_RE.match(q_stripped)
    effective_q = (
        q_stripped[polite_prefix.end() :].strip() if polite_prefix else q_stripped
    )
    is_polite_request = bool(polite_prefix)
    is_question = (not is_polite_request) and (
        q_stripped.endswith("?") or bool(_QUESTION_START_RE.match(q_stripped))
    )

    if _CREATE_INVOICE_RE.search(effective_q) and not is_question:
        return _plan_create_invoice(effective_q, store=store, ws=ws, today=today)

    about_deadlines = _DEADLINE_WORDS_RE.search(effective_q) and not _SUPPLIER_WORDS_RE.search(
        effective_q
    )
    if (
        _WHATSAPP_REMINDER_RE.search(effective_q)
        and not about_deadlines
        and not q_stripped.lower().startswith(("what is ", "how does "))
    ):
        return _plan_whatsapp_reminders(store=store, ws=ws, today=today)

    if _APPROVE_ACTION_RE.search(effective_q) and not is_question:
        return _plan_approve_clean_bills(effective_q, ws=ws, today=today)

    return None
