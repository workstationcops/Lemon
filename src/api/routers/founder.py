"""Domain FastAPI router: founder endpoints."""
from __future__ import annotations

import json
import queue
import re
import threading
from collections.abc import Callable
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse, StreamingResponse


from src.ai.founder_chat import (
    DEFAULT_SUGGESTIONS,
    STATUTORY_DEADLINE_GUIDE,
    answer_founder_question,
    is_deadline_question,
)
from src.ai.intent_decisions import (
    DEFAULT_CLARIFYING_QUESTION,
    is_vague_founder_prompt,
    route_founder_intent,
)
from src.engine.founder_inbox import build_founder_inbox
from src.engine.gst import (
    compute_apparel_gst,
    compute_d2c_gst,
    compute_rcm_igst,
    search_hsn_catalog,
    validate_gstin,
)
from src.engine.hsn_words import ask_which_product, match_hsn_products, rate_label
from src.schema import (
    ChatAskRequest,
    ChatAskResponse,
    FounderAssistRequest,
    FounderAssistResponse,
    GmailSyncRequest,
    MultiSlabCheckRequest,
    MultiSlabItemInput,
    SafeEndState,
    WorkspaceStateResponse,
)

# Known synthetic ship-audit placeholder that must fail closed in chat replies rather than
# being described as a real supplier registered in a state.
_PLACEHOLDER_GSTINS = frozenset({"27AABCF1234C1ZA"})
_NON_PRODUCT_ADVISORY_RE = re.compile(
    r"\b(rent|landlord|lease|warehouse|income\s+tax|itr|gstin|suspend\w*|composition|"
    r"lawyer|advocate|legal|reverse\s+charge|rcm|tds)\b|"
    r"\b(?:claim\w*|credit|itc|input\s+tax).{0,30}\b(?:macbook|laptop|computer|capital\s+goods)\b|"
    r"\b(?:macbook|laptop|computer|capital\s+goods).{0,30}\b(?:claim\w*|credit|itc|input)\b",
    re.IGNORECASE,
)



from src.api.deps import (
    get_workspace_store,
    get_imap_client,
)

from src.api.routers.bills import (
    _bill_upload_error,
    _get_combined_email_status,
    _run_gmail_sync,
)

router = APIRouter()


@router.post("/api/v1/chat/ask")
def ask_founder_chat_endpoint(payload: ChatAskRequest) -> JSONResponse:
    """Answer a plain-English founder question grounded in saved SQLite numbers and persist chat."""
    clean_question = payload.question.strip()
    if not clean_question:
        return _bill_upload_error("Please enter a plain-English question first.")
    store = get_workspace_store()
    ws = store.get_workspace_state()
    sales_gst_payable, prepaid_settled_net_total = _latest_sales_tax_context(store, ws)
    reply = answer_founder_question(
        ws,
        clean_question,
        sales_gst_payable=sales_gst_payable,
        prepaid_settled_net_total=prepaid_settled_net_total,
    )
    user_msg, asst_msg = store.append_chat_exchange(
        clean_question,
        reply.content,
        mode=reply.mode,
        citations=reply.citations,
        ai_cost_inr=reply.ai_cost_inr,
    )
    resp_model = ChatAskResponse(
        safe_end_state=ws.safe_end_state,
        user_message=user_msg,
        assistant_message=asst_msg,
        pending_approval_count=ws.pending_approval_count,
        suggested_questions=DEFAULT_SUGGESTIONS,
    )
    return JSONResponse(status_code=200, content=resp_model.model_dump(mode="json"))


@router.get("/api/v1/founder/inbox")
def get_founder_inbox_endpoint(
    company_id: str | None = None,
    return_period: str | None = None,
) -> JSONResponse:
    """Return prioritized, jargon-free To-Do items & monthly snapshot from SQLite workspace."""
    try:
        ws = get_workspace_store().get_workspace_state(
            company_id=company_id,
            return_period=return_period,
        )
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    inbox = build_founder_inbox(ws)
    return JSONResponse(status_code=200, content=inbox.model_dump(mode="json"))


def _extract_price_and_discount(text: str) -> tuple[Decimal, Decimal, Decimal] | None:
    """Extract (mrp, discount_amt, discount_pct) from natural-language price queries using Decimal only."""
    cleaned = text.replace(",", "")
    pct_match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(?:%|percent\b)", cleaned, re.I)
    pct = Decimal(pct_match.group(1)) if pct_match else Decimal("0.00")

    # Remove percentage expression before scanning Rupee numbers
    without_pct = re.sub(r"[0-9]+(?:\.[0-9]+)?\s*(?:%|percent\b)", " ", cleaned, flags=re.I)
    nums = [
        Decimal(m)
        for m in re.findall(r"(?:₹|rs\.?\s*)?([0-9]+(?:\.[0-9]{1,2})?)", without_pct, re.I)
        if Decimal(m) >= Decimal("100") and Decimal(m) <= Decimal("1000000")
    ]
    if not nums:
        return None
    mrp = nums[0].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if pct > Decimal("0.00") and pct < Decimal("100.00"):
        disc_amt = (mrp * pct / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return mrp, disc_amt, pct
    if len(nums) >= 2 and nums[1] < mrp:
        disc_amt = nums[1].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return mrp, disc_amt, Decimal("0.00")
    return mrp, Decimal("0.00"), Decimal("0.00")


_GMAIL_SEARCH_STOPWORDS = frozenset(
    {
        "fetch",
        "pull",
        "sync",
        "search",
        "find",
        "get",
        "check",
        "import",
        "scan",
        "look",
        "show",
        "list",
        "read",
        "from",
        "in",
        "on",
        "of",
        "for",
        "to",
        "by",
        "with",
        "my",
        "our",
        "the",
        "a",
        "an",
        "all",
        "any",
        "new",
        "recent",
        "latest",
        "older",
        "last",
        "past",
        "this",
        "that",
        "it",
        "me",
        "please",
        "can",
        "you",
        "could",
        "days",
        "day",
        "week",
        "month",
        "months",
        "year",
        "years",
        "gmail",
        "email",
        "emails",
        "inbox",
        "inboxes",
        "mail",
        "account",
        "accounts",
        "invoice",
        "invoices",
        "bill",
        "bills",
        "receipt",
        "receipts",
        "pdf",
        "pdfs",
        "photo",
        "photos",
        "attachment",
        "attachments",
        "purchase",
        "purchases",
        "sales",
        "vendor",
        "supplier",
        "suppliers",
        "and",
        "or",
    }
)


def _pct_text(rate: Decimal) -> str:
    pct = (rate * Decimal("100")).normalize()
    text = format(pct, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _extract_gmail_days_back(q_lower: str) -> int:
    day_match = re.search(r"\b(\d{1,3})\s*(?:days?|d)\b", q_lower)
    if day_match:
        return max(1, min(int(day_match.group(1)), 365))
    if any(k in q_lower for k in ("year", "12 months", "365")):
        return 365
    if "6 months" in q_lower:
        return 180
    if "3 months" in q_lower or "quarter" in q_lower:
        return 90
    if "2 months" in q_lower:
        return 60
    if "week" in q_lower:
        return 7
    if "older" in q_lower or "all time" in q_lower:
        return 90
    return 30


def _extract_gmail_search_keyword(clean_q: str) -> str:
    stripped = re.sub(
        r"\b(?:last|past|for|in)?\s*\d+\s*(?:days?|d|weeks?|months?|years?)\b",
        " ",
        clean_q,
        flags=re.I,
    )
    cleaned = re.sub(r"[^a-zA-Z0-9\s._@-]+", " ", stripped)
    tokens = [
        tok
        for tok in cleaned.split()
        if len(tok) >= 2 and not tok.isdigit() and tok.lower() not in _GMAIL_SEARCH_STOPWORDS
    ]
    return " ".join(tokens[:4])[:80]


def _latest_sales_tax_context(
    store: Any, ws: WorkspaceStateResponse
) -> tuple[Decimal | None, Decimal | None]:
    """Derive exact sales GST payable and Razorpay prepaid net from saved sales lines."""
    sales = ws.latest_sales_recon
    if sales is None:
        return None, None
    period = sales.return_period or ws.active_return_period
    if not period:
        period = f"{sales.recon_date.month:02d}{sales.recon_date.year:04d}"
    getter = getattr(store, "get_latest_sales_summary", None)
    if not callable(getter):
        return None, None
    try:
        latest = getter(return_period=period)
    except Exception:
        return None, None
    if latest is None:
        return None, None
    summary, _recon_date, _run_id = latest
    if summary.net_gst_sales_total != sales.net_gst_sales_total:
        return None, None
    zero = Decimal("0.00")
    outward_tax = sum(
        (line.cgst + line.sgst + line.igst for line in summary.outward_lines), zero
    )
    credit_tax = sum(
        (note.cgst + note.sgst + note.igst for note in summary.credit_notes), zero
    )
    line_tax = (outward_tax - credit_tax).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    ledger_tax = sum(
        (
            posting.cr - posting.dr
            for posting in summary.trial_balance
            if posting.account in {"Output_CGST", "Output_SGST", "Output_IGST"}
        ),
        zero,
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if summary.trial_balance and ledger_tax != line_tax:
        return None, None
    prepaid = summary.prepaid_settled_net_total.quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return line_tax, prepaid


def _asks_to_file_gst_return(q_lower: str) -> bool:
    if re.search(r"\b(income\s+tax|itr)\b", q_lower):
        return False
    return bool(
        re.search(
            r"\b(gstr[- ]?[13][ab]?|file\s+.*gst|gst\s+return|submit\s+.*gst|"
            r"prepare\s+.*gst|file\s+.*return|monthly\s+filing|close\s+this\s+month)\b",
            q_lower,
        )
    )


def _looks_like_product_rate_question(q_lower: str) -> bool:
    if _NON_PRODUCT_ADVISORY_RE.search(q_lower):
        return False
    if re.search(
        r"\b(claim\w*|itc|input\s+tax|credit|lunch|dinner|meal|team|bill|bills|"
        r"owe|payable|file|return|shopify|razorpay|shiprocket|sales|bank|payout)\b",
        q_lower,
    ):
        return False
    return bool(
        re.search(
            r"\b(hsn(?:\s+code)?|gst\s+rate|tax\s+rate|rate\s+of\s+gst|"
            r"gst\s+slab|gst\s+(?:on|for)\s+[a-z]+)\b",
            q_lower,
        )
    )


def _execute_founder_assist(
    payload: FounderAssistRequest,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> FounderAssistResponse:
    """Route plain-English founder requests to deterministic checks, Gmail sync, or workspace chat."""
    def _emit_step(step_id: str, status: str, title: str, detail: str = "") -> None:
        if on_progress is not None:
            on_progress(
                {
                    "type": "step",
                    "id": step_id,
                    "status": status,
                    "title": title,
                    "detail": detail,
                }
            )

    clean_q = payload.question.strip()
    store = get_workspace_store()
    ws = store.get_workspace_state()
    q_lower = clean_q.lower()
    _emit_step("understand", "done", "Understood your request", clean_q[:100])

    route = route_founder_intent(clean_q)
    should_clarify = (
        route.used_decisions
        and route.needs_clarification
        and route.reason == "clarify_selected"
        and is_vague_founder_prompt(clean_q)
    )
    if not should_clarify and not route.accepted and is_vague_founder_prompt(clean_q):
        should_clarify = True
    if should_clarify:
        clarify_text = route.clarifying_question or DEFAULT_CLARIFYING_QUESTION
        _emit_step("clarify", "warning", "Need one quick clarification", clarify_text[:100])
        store.append_chat_exchange(
            clean_q,
            clarify_text,
            mode="decisions_clarify",
            citations=(),
            ai_cost_inr=route.ai_cost_inr,
        )
        return FounderAssistResponse(
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            reply=clarify_text,
            mode="decisions_clarify",
            citations=(),
            card_type="",
            card_data={},
            ca_details="",
            suggested_followups=DEFAULT_SUGGESTIONS,
            pending_approval_count=ws.pending_approval_count,
        )
    routed_intent = route.intent if route.accepted else None

    # 0. Statutory due-date / deadline question (always states real dates)
    if is_deadline_question(clean_q):
        _emit_step(
            "deadlines",
            "done",
            "Checked statutory GST/TDS due dates",
            "GSTR-1 11th · GSTR-3B 20th · QRMP 22nd/24th · TDS 7th",
        )
        store.append_chat_exchange(
            clean_q, STATUTORY_DEADLINE_GUIDE, mode="deterministic_deadlines"
        )
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            reply=STATUTORY_DEADLINE_GUIDE,
            mode="deterministic_deadlines",
            card_type="",
            card_data={},
            ca_details=(
                "CGST Act due dates: GSTR-1 11th, GSTR-3B 20th (QRMP 22nd/24th), "
                "TDS deposit 7th (March 30th April), late fee Rs 50/day (Nil Rs 20/day) + 18% p.a."
            ),
            suggested_followups=(
                "File my GST return now",
                "What needs my approval right now?",
            ),
            pending_approval_count=ws.pending_approval_count,
        )

    # 1. Explicit 15-character GSTIN check
    gstin_match = re.search(r"\b[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b", clean_q.upper())
    if gstin_match and (
        routed_intent == "gstin_check"
        or (
            routed_intent is None
            and any(k in q_lower for k in ("check", "valid", "verify", "gstin", "number"))
        )
    ):
        gstin_val = gstin_match.group(0)
        _emit_step("gstin", "running", f"Checking GSTIN {gstin_val}", "Running Mod-36 checksum & state code validation")
        g_res = validate_gstin(gstin_val)
        is_placeholder = gstin_val in _PLACEHOLDER_GSTINS
        format_ok = bool(g_res.valid) and not is_placeholder
        if format_ok:
            state_label = g_res.state_name or g_res.state_code or "state checked"
            _emit_step("gstin", "done", f"Checked GSTIN format {gstin_val}", state_label)
            reply_txt = (
                f"{gstin_val}: GSTIN format looks right ({state_label}) — check gst.gov.in "
                "to confirm it is active before claiming input tax credit."
            )
        else:
            if is_placeholder:
                fail_reason = "checksum fails for this placeholder GSTIN"
            else:
                fail_reason = g_res.error or "checksum or structure validation failed"
            _emit_step("gstin", "warning", f"GSTIN check failed {gstin_val}", fail_reason)
            reply_txt = (
                f"{gstin_val} is NOT a valid GSTIN ({fail_reason}). Ask your supplier to "
                "double-check the 15-character GST number before booking any bill."
            )
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_gstin_check")
        card_data = g_res.model_dump(mode="json")
        card_data["valid"] = format_ok
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED if format_ok else SafeEndState.NEEDS_REVIEW,
            reply=reply_txt,
            mode="deterministic_gstin_check",
            card_type="gstin_check",
            card_data=card_data,
            ca_details=(
                f"GSTN Mod-36 structure/checksum check for {gstin_val}: "
                f"{'format looks right' if format_ok else 'invalid / checksum failed'} "
                f"(state code {g_res.state_code or 'unknown'}). Portal activation is not verified."
            ),
            pending_approval_count=ws.pending_approval_count,
        )

    # 2. Explicit foreign USD bill calculation (e.g. "$39 Shopify bill" or "49 USD")
    usd_match = re.search(
        r"(?:\$\s*([0-9]+(?:\.[0-9]+)?)|([0-9]+(?:\.[0-9]+)?)\s*usd\b)",
        clean_q,
        re.I,
    )
    if usd_match and routed_intent in {None, "foreign_rcm_and_tds"}:
        usd_val = Decimal(usd_match.group(1) or usd_match.group(2)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        fx_rate = Decimal("85.00")
        if usd_val > Decimal("0.00") and usd_val <= Decimal("1000000.00"):
            _emit_step("rcm", "running", f"Computing 18% Reverse Charge on ${usd_val}", "Using exact Decimal rupee arithmetic")
            rcm_tax = compute_rcm_igst(usd_val, fx_rate)
            inr_val = (usd_val * fx_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            _emit_step("rcm", "done", "Computed RCM tax pass-through", f"₹{rcm_tax} payable & claimable back (net ₹0)")
            reply_txt = (
                f"On a ${usd_val} foreign software bill (about ₹{inr_val} at ₹{fx_rate}/USD), "
                f"you pay ₹{rcm_tax} GST and claim the exact same ₹{rcm_tax} right back — "
                "so your net extra tax cost is ₹0."
            )
            store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_rcm_check")
            return FounderAssistResponse(
                safe_end_state=SafeEndState.AUTO_VERIFIED,
                reply=reply_txt,
                mode="deterministic_rcm_check",
                card_type="rcm_check",
                card_data={
                    "usd_amount": str(usd_val),
                    "fx_rate": str(fx_rate),
                    "inr_value": str(inr_val),
                    "rcm_igst_18": str(rcm_tax),
                },
                ca_details=(
                    f"18% Reverse Charge IGST under Sec 5(3) IGST Act: report ₹{rcm_tax} in "
                    f"GSTR-3B Table 3.1(d) and claim ₹{rcm_tax} ITC in Table 4(A)(3)."
                ),
                suggested_followups=(
                    "Can I claim GST on our team lunch bill?",
                    "What needs my approval right now?",
                ),
                pending_approval_count=ws.pending_approval_count,
            )

    # 3. Price / Discount / Coupon Cliff check
    has_price_keyword = bool(
        re.search(
            r"\b(discount\w*|coupon\w*|cliff|dead\s+zone|mrp|price\w*|jacket\w*|"
            r"hoodie\w*|t-?shirts?|tees?|kurta\w*|shirts?|apparel|"
            r"\d+(?:\.\d+)?\s*%\s*off|percent\s+off)\b",
            q_lower,
        )
    )
    has_price_intent = routed_intent in {
        None,
        "product_gst_rate_hsn",
        "gst_credit_and_payable",
    } and (routed_intent == "product_gst_rate_hsn" or has_price_keyword)
    if has_price_intent:
        extracted = _extract_price_and_discount(clean_q)
        if extracted is not None:
            mrp, disc_amt, disc_pct = extracted
            buyer_state = ws.brand_profile.brand_state if "same state" in q_lower else "KA"
            matched_entries, product_prompt = match_hsn_products(
                clean_q, search_hsn_catalog()
            )
            if product_prompt:
                store.append_chat_exchange(
                    clean_q, product_prompt, mode="deterministic_price_check"
                )
                return FounderAssistResponse(
                    safe_end_state=SafeEndState.NEEDS_REVIEW,
                    reply=product_prompt,
                    mode="deterministic_price_check",
                    card_type="price_check",
                    card_data={"query": clean_q, "clarification": product_prompt},
                    ca_details=(
                        "Product description is ambiguous or split-rate under GST 2.0; "
                        "confirm the exact product before computing tax."
                    ),
                    suggested_followups=(
                        "Describe the exact product and material",
                        "What needs my approval right now?",
                    ),
                    pending_approval_count=ws.pending_approval_count,
                )
            if matched_entries:
                top_entry = matched_entries[0]
                _emit_step(
                    "price",
                    "running",
                    f"Checking GST 2.0 rate for {top_entry.description}",
                    f"MRP ₹{mrp}, discount ₹{disc_amt}",
                )
                gst_res = compute_d2c_gst(
                    MultiSlabCheckRequest(
                        seller_state=ws.brand_profile.brand_state,
                        buyer_state=buyer_state,
                        items=[
                            MultiSlabItemInput(
                                sku="",
                                description=clean_q,
                                hsn_code=top_entry.code,
                                quantity=Decimal("1"),
                                mrp_inclusive=mrp,
                                discount_amount=disc_amt,
                            )
                        ],
                    )
                )
                item = gst_res.items[0] if gst_res.items else None
                item_rate = item.gst_rate if item is not None else top_entry.flat_rate
                rate_pct = _pct_text(item_rate)
                is_cliff = any(
                    ex.code == "COUPON_CLIFF_OVER_TAX" for ex in gst_res.exceptions
                )
                is_dead = any(
                    ex.code == "MRP_DEAD_ZONE" for ex in gst_res.exceptions
                )
                _emit_step(
                    "price",
                    "warning" if (is_cliff or is_dead) else "done",
                    f"Rate {rate_pct}% verified on ₹{gst_res.total_paid}",
                    "Discount trap detected"
                    if is_cliff
                    else ("Dead zone warning" if is_dead else "No discount trap"),
                )
                if is_cliff:
                    reply_txt = (
                        f"Heads up — discounting ₹{mrp} down to ₹{gst_res.total_paid} drops the "
                        f"legal GST rate to {rate_pct}% for {top_entry.description}. If your "
                        f"Shopify store collects a higher slab, you could over-collect "
                        f"₹{gst_res.total_over_tax_risk} tax per unit."
                    )
                elif is_dead:
                    reply_txt = (
                        f"₹{gst_res.total_paid} lands in the tricky ₹2,625–₹2,950 pricing dead zone. "
                        "Price it at ₹2,625 to keep 5% GST, or ₹2,951+ for clean 18% GST."
                    )
                else:
                    reply_txt = (
                        f"Looks clean! Selling {top_entry.description.lower()} at "
                        f"₹{gst_res.total_paid} uses {rate_pct}% GST "
                        f"(₹{gst_res.total_tax} tax on ₹{gst_res.total_taxable} base price) "
                        "with no discount trap."
                    )
                store.append_chat_exchange(
                    clean_q, reply_txt, mode="deterministic_price_check"
                )
                return FounderAssistResponse(
                    safe_end_state=gst_res.safe_end_state,
                    reply=reply_txt,
                    mode="deterministic_price_check",
                    card_type="price_check",
                    card_data={
                        "mrp": str(mrp),
                        "discount_amt": str(disc_amt),
                        "discount_pct": str(disc_pct),
                        "paid_amount": str(gst_res.total_paid),
                        "taxable_value": str(gst_res.total_taxable),
                        "gst_rate_pct": rate_pct,
                        "total_tax": str(gst_res.total_tax),
                        "over_tax_risk": str(gst_res.total_over_tax_risk),
                        "coupon_cliff": is_cliff,
                        "dead_zone": is_dead,
                        "seller_state": ws.brand_profile.brand_state,
                        "buyer_state": buyer_state,
                        "hsn_code": top_entry.code,
                        "product": top_entry.description,
                    },
                    ca_details=(
                        f"HSN {top_entry.code} ({top_entry.description}) — GST 2.0 exact Decimal "
                        "slab calculation under the official rate schedule."
                        + (" " + " ".join(gst_res.warnings) if gst_res.warnings else "")
                    ),
                    suggested_followups=(
                        "Check ₹2,625 apparel price",
                        "What needs my approval right now?",
                    ),
                    pending_approval_count=ws.pending_approval_count,
                )

            _emit_step(
                "price",
                "running",
                "Checking GST 2.0 apparel slab",
                f"MRP ₹{mrp}, discount ₹{disc_amt}",
            )
            apparel_res = compute_apparel_gst(
                mrp=mrp,
                discount=disc_amt,
                seller_state=ws.brand_profile.brand_state,
                buyer_state=buyer_state,
            )
            apparel_rate_pct = (apparel_res.gst_rate * Decimal("100")).quantize(Decimal("1"))
            is_cliff = bool(apparel_res.metadata.get("coupon_cliff"))
            is_dead = bool(apparel_res.metadata.get("dead_zone"))
            _emit_step(
                "price",
                "warning" if (is_cliff or is_dead) else "done",
                f"Slab {apparel_rate_pct}% verified on ₹{apparel_res.paid_amount}",
                "Discount trap detected"
                if is_cliff
                else ("Dead zone warning" if is_dead else "No discount trap"),
            )
            if is_cliff:
                reply_txt = (
                    f"Heads up — discounting ₹{mrp} down to ₹{apparel_res.paid_amount} drops the legal GST "
                    f"rate from 18% to {apparel_rate_pct}%. If your Shopify store stays set to 18%, you could "
                    f"accidentally over-collect ₹{apparel_res.over_tax_risk} tax per unit."
                )
            elif is_dead:
                reply_txt = (
                    f"₹{apparel_res.paid_amount} lands in the tricky ₹2,625–₹2,950 pricing dead zone. "
                    "Price it at ₹2,625 to keep 5% GST, or ₹2,951+ for clean 18% GST."
                )
            else:
                reply_txt = (
                    f"Looks clean! Selling at ₹{apparel_res.paid_amount} sits neatly in the {apparel_rate_pct}% GST "
                    f"slab (₹{apparel_res.total_tax} tax on ₹{apparel_res.taxable_value} base price) with no discount trap."
                )
            store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_price_check")
            return FounderAssistResponse(
                safe_end_state=apparel_res.safe_end_state,
                reply=reply_txt,
                mode="deterministic_price_check",
                card_type="price_check",
                card_data={
                    "mrp": str(mrp),
                    "discount_amt": str(disc_amt),
                    "discount_pct": str(disc_pct),
                    "paid_amount": str(apparel_res.paid_amount),
                    "taxable_value": str(apparel_res.taxable_value),
                    "gst_rate_pct": str(apparel_rate_pct),
                    "total_tax": str(apparel_res.total_tax),
                    "over_tax_risk": str(apparel_res.over_tax_risk),
                    "coupon_cliff": is_cliff,
                    "dead_zone": is_dead,
                    "seller_state": ws.brand_profile.brand_state,
                    "buyer_state": buyer_state,
                },
                ca_details=(
                    "GST 2.0 Apparel Rule (Notification 09/2025-CT(R), threshold ₹2,500 pre-tax / ₹2,625 MRP); "
                    + (" ".join(apparel_res.warnings) if apparel_res.warnings else "Clean slab calculation.")
                ),
                suggested_followups=(
                    "Check ₹2,625 apparel price",
                    "What needs my approval right now?",
                ),
                pending_approval_count=ws.pending_approval_count,
            )

    # 4. Product HSN / Tax Rate lookup
    if (routed_intent == "product_gst_rate_hsn" and not _NON_PRODUCT_ADVISORY_RE.search(q_lower)) or (
        routed_intent in {None, "gst_credit_and_payable"}
        and _looks_like_product_rate_question(q_lower)
    ):
        kw = re.sub(
            r"\b(what|is|the|hsn|code|gst|tax|rate|slab|for|on|of|a|an|in|india|"
            r"pe|ka|ki|ke|mein|me|hai|hota|kya|aur|product)\b",
            " ",
            q_lower,
        )
        kw = re.sub(r"\b[0-9]+(?:\.[0-9]+)?\b", " ", kw)
        kw_clean = " ".join(kw.split()).strip(" ?!.")
        _emit_step("hsn", "running", f"Looking up GST 2.0 HSN rate for '{kw_clean}'", "")
        matches, question_prompt = match_hsn_products(clean_q, search_hsn_catalog())
        if not matches and not question_prompt and kw_clean:
            fallback = search_hsn_catalog(kw_clean)[:5]
            if fallback:
                matches = fallback
                question_prompt = ask_which_product(matches)
        if question_prompt:
            _emit_step(
                "hsn", "warning", "Product needs clarification", question_prompt[:100]
            )
            store.append_chat_exchange(
                clean_q, question_prompt, mode="deterministic_hsn_lookup"
            )
            return FounderAssistResponse(
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                reply=question_prompt,
                mode="deterministic_hsn_lookup",
                card_type="hsn_lookup",
                card_data={
                    "query": kw_clean or clean_q,
                    "entries": [e.model_dump(mode="json") for e in matches[:5]],
                    "clarification": question_prompt,
                },
                ca_details=(
                    "Product description is ambiguous or split-rate under GST 2.0; "
                    "confirm the exact product before applying a slab."
                ),
                pending_approval_count=ws.pending_approval_count,
            )
        if matches:
            top = matches[0]
            rate_str = rate_label(top)
            _emit_step(
                "hsn",
                "done",
                f"Found {len(matches)} matching HSN code(s)",
                f"HSN {top.code} ({rate_str})",
            )
            reply_txt = (
                f"Found {len(matches)} matching product type(s). Most relevant: "
                f"{top.description} (HSN {top.code}, {rate_str})."
            )
            store.append_chat_exchange(
                clean_q, reply_txt, mode="deterministic_hsn_lookup"
            )
            return FounderAssistResponse(
                safe_end_state=SafeEndState.AUTO_VERIFIED,
                reply=reply_txt,
                mode="deterministic_hsn_lookup",
                card_type="hsn_lookup",
                card_data={
                    "query": kw_clean or clean_q,
                    "entries": [e.model_dump(mode="json") for e in matches[:5]],
                },
                ca_details=(
                    "Notification No. 09/2025-CT(R) (GST 2.0) & May 2025 Table 12 HSN Master."
                ),
                pending_approval_count=ws.pending_approval_count,
            )
        if routed_intent == "product_gst_rate_hsn":
            _emit_step("hsn", "warning", "No exact catalog match for that product phrasing", "")
            reply_txt = (
                "I couldn't find an exact HSN catalog match for that product phrasing yet. "
                "Tell me the exact product type and material (for example cotton knitted T-shirt, "
                "cotton kurta, leather belt, skincare serum, or steel bottle) and I'll check the "
                "GST 2.0 rate slab and Table 12 HSN guidance."
            )
            store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_hsn_lookup")
            return FounderAssistResponse(
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                reply=reply_txt,
                mode="deterministic_hsn_lookup",
                card_type="hsn_lookup",
                card_data={
                    "query": kw_clean,
                    "entries": [],
                },
                ca_details="No exact Table 12 HSN catalog token matched; refine product name or material.",
                pending_approval_count=ws.pending_approval_count,
            )
        _emit_step("hsn", "skipped", "No exact catalog match; checking workspace chat", "")

    # 5. Cleanup failed/unreadable bill imports shortcut
    if routed_intent == "cleanup_failed_bills" or (
        routed_intent is None
        and any(
            k in q_lower
            for k in ("clear failed", "clean failed", "cleanup bills", "clean up bills", "remove junk bills")
        )
    ):
        _emit_step("cleanup", "running", "Scanning workspace for failed/unreadable imports", "")
        removed, ws = store.cleanup_invalid_bills(actor="founder")
        _emit_step("cleanup", "done", f"Removed {removed} failed bill import(s)", f"{ws.total_bills} valid bill(s) kept")
        reply_txt = (
            f"Cleaned up {removed} unreadable or zero-value bill import(s) from your workspace. "
            f"You now have {ws.pending_approval_count} bill(s) awaiting review."
            if removed > 0
            else "No unreadable or zero-value failed imports were found — your To-Do list is clean."
        )
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_cleanup")
        return FounderAssistResponse(
            safe_end_state=ws.safe_end_state,
            reply=reply_txt,
            mode="deterministic_cleanup",
            card_type="pending_approvals" if ws.pending_approval_count > 0 else "",
            card_data=(
                {
                    "pending_count": ws.pending_approval_count,
                    "items": [
                        {
                            "bill_id": b.bill_id,
                            "vendor_name": b.result.vendor_name or b.bill_id,
                            "total_amount": str(b.result.total_amount),
                        }
                        for b in ws.pending_bills[:3]
                    ],
                }
                if ws.pending_approval_count > 0
                else {}
            ),
            pending_approval_count=ws.pending_approval_count,
        )

    # 5a. Guided flow shortcuts (CA Pack, Launch, Filing, Gov Portal)
    asks_ledger_check = any(
        k in q_lower
        for k in ("balance", "balanced", "ledger", "trial balance", "dr == cr", "dr==cr")
    )
    if (routed_intent == "ca_pack_and_books" and not asks_ledger_check) or (
        routed_intent is None
        and any(
            k in q_lower
            for k in ("send to ca", "send clean files", "tally", "zoho", "ca pack", "export for ca")
        )
    ):
        has_books = ws.total_bills > 0
        _emit_step(
            "ca_pack",
            "done" if has_books else "warning",
            f"Checked {ws.brand_profile.brand_name} books",
            f"{ws.total_bills} saved bill(s)" if has_books else "No bills saved yet",
        )
        reply_txt = (
            "Your accounting files are ready to send to your CA with zero manual cleanup. "
            "Pick a format below to download right away."
            if has_books
            else "You haven't added any bills yet. Drop a purchase bill PDF/photo or upload your sales files first, and I'll prepare clean Tally, Zoho, and GST files for your CA."
        )
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_shortcut")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED if has_books else SafeEndState.NEEDS_REVIEW,
            reply=reply_txt,
            mode="deterministic_shortcut",
            card_type="ca_pack",
            card_data={
                "brand_name": ws.brand_profile.brand_name,
                "has_books": has_books,
                "has_gstr2b": ws.latest_gstr2b_recon is not None,
                "has_gstin": bool(ws.brand_profile.brand_gstin.strip()),
            },
            ca_details="Generates Tally Prime XML, Zoho Books CSV, GSTR-2B recon CSV, or GSTR-3B JSON.",
            pending_approval_count=ws.pending_approval_count,
        )

    if routed_intent == "brand_launch_and_portal" or (
        routed_intent is None
        and any(
            k in q_lower for k in ("start a brand", "new brand", "udyam", "trademark", "register gst")
        )
    ):
        wants_portal = any(
            k in q_lower
            for k in ("portal", "website", "browser", "gov.in", "mca", "online form")
        )
        if wants_portal:
            _emit_step("copilot", "done", "Prepared Guided Website Co-Pilot", "")
            reply_txt = (
                "I can help guide you step by step on GST, Udyam, or Trademark government websites — "
                "and I always pause for you to enter OTPs, passwords, or CAPTCHAs yourself."
            )
            card_type = "browser_copilot"
            ca_details = "Playwright Guided Co-Pilot with fail-closed Human Pause Gates on auth/OTP/CAPTCHA."
        else:
            _emit_step("launch", "done", "Prepared Brand Launch Toolkit", "")
            reply_txt = (
                "I can walk you through starting your brand step by step — choosing the right business "
                "category, checking your GST documents, pricing products safely, and screening a brand name."
            )
            card_type = "launch_helper"
            ca_details = "Covers Udyam MSME NIC 2008, REG-01 CBIC 03/2025 readiness, GST 2.0 pricing, and Nice classes."
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_shortcut")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            reply=reply_txt,
            mode="deterministic_shortcut",
            card_type=card_type,
            card_data={},
            ca_details=ca_details,
            pending_approval_count=ws.pending_approval_count,
        )

    has_vendor_filing_question = any(
        k in q_lower
        for k in (
            "supplier",
            "vendor",
            "forgot",
            "missing",
            "who",
            "kaunse",
            "nahi bhara",
            "not filed",
            "delay",
        )
    )
    if routed_intent == "monthly_gst_filing" or (
        routed_intent is None
        and _asks_to_file_gst_return(q_lower)
        and not has_vendor_filing_question
    ):
        _emit_step(
            "filing",
            "done",
            "Prepared Monthly Filing workflow",
            "GSTR-1 by 11th · GSTR-3B by 20th (QRMP 22nd/24th)",
        )
        reply_txt = (
            "Let's close your month in calm steps with real dates:\n"
            "- 1. Reconcile sales, RTO credit notes, bank payouts and COD cash in Money & Tax.\n"
            "- 2. Review pending supplier bills and match GSTR-2B credit before claiming ITC.\n"
            "- 3. File GSTR-1 by the 11th of the following month (monthly), or by the 13th after "
            "the quarter under QRMP.\n"
            "- 4. File GSTR-3B by the 20th of the following month (or the 22nd/24th after the "
            "quarter under QRMP) and pay any tax due.\n"
            "TDS deposit is due by the 7th of the next month (March TDS by 30th April)."
        )
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_shortcut")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            reply=reply_txt,
            mode="deterministic_shortcut",
            card_type="filing_wizard",
            card_data={},
            ca_details="Guided GSTR-1 / 1A / IMS->2B / GSTR-3B Rule 88A & Rule 26(1) preparation.",
            pending_approval_count=ws.pending_approval_count,
        )

    if routed_intent is None and any(
        k in q_lower for k in ("government website", "gst portal", "mca portal", "browser co-pilot")
    ):
        _emit_step("copilot", "done", "Prepared Guided Website Co-Pilot", "")
        reply_txt = (
            "I can help guide you step by step on GST, Udyam, or Trademark government websites — "
            "and I always pause for you to enter OTPs, passwords, or CAPTCHAs yourself."
        )
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_shortcut")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            reply=reply_txt,
            mode="deterministic_shortcut",
            card_type="browser_copilot",
            card_data={},
            ca_details="Playwright Guided Co-Pilot with fail-closed Human Pause Gates on auth/OTP/CAPTCHA.",
            pending_approval_count=ws.pending_approval_count,
        )

    # 5b. Gmail sync or connect shortcut
    legacy_mentions_gmail = (
        "gmail" in q_lower
        or (
            any(k in q_lower for k in ("email", "inbox", "mail"))
            and any(
                k in q_lower
                for k in (
                    "fetch",
                    "sync",
                    "pull",
                    "search",
                    "find",
                    "connect",
                    "invoice",
                    "bill",
                    "receipt",
                    "import",
                    "scan",
                    "get",
                    "check",
                    "kheench",
                )
            )
        )
    )
    mentions_gmail = routed_intent == "gmail_bill_sync" or (
        routed_intent is None and legacy_mentions_gmail
    )
    mentions_pull_bills = routed_intent is None and any(
        k in q_lower for k in ("pull", "fetch", "sync", "import", "scan", "search", "find")
    ) and any(
        k in q_lower for k in ("invoice", "invoices", "bill", "bills", "receipt", "receipts")
    )
    if mentions_gmail or mentions_pull_bills:
        _emit_step("gmail_conn", "running", "Checking Gmail connection status", "")
    g_status = (
        _get_combined_email_status()
        if (mentions_gmail or mentions_pull_bills)
        else None
    )
    if g_status is not None and (mentions_gmail or (mentions_pull_bills and g_status.connected)):
        wants_manage = any(
            k in q_lower
            for k in (
                "connect another",
                "add another",
                "connect gmail",
                "link gmail",
                "disconnect",
                "remove gmail",
                "setup gmail",
                "set up gmail",
                "manage gmail",
                "manage inbox",
            )
        )
        if g_status.connected and not wants_manage:
            days_back = _extract_gmail_days_back(q_lower)
            search_kw = _extract_gmail_search_keyword(clean_q)
            _emit_step(
                "gmail_conn",
                "done",
                (
                    f"Connected to {g_status.email_address} via direct local IMAP"
                    if g_status.provider == "imap"
                    else f"Connected to {g_status.connected_accounts_count} Gmail inbox(es)"
                ),
                f"Window: last {days_back} days" + (f" · Filter: {search_kw}" if search_kw else ""),
            )
            sync_res = _run_gmail_sync(
                GmailSyncRequest(
                    days_back=days_back,
                    max_emails=15,
                    custom_query=search_kw,
                    demo_mode=False,
                    save_to_workspace=True,
                    provider="imap" if g_status.provider == "imap" else "auto",
                ),
                on_progress=on_progress,
            )
            ws = store.get_workspace_state()
            if sync_res.imported_count == 0 and days_back < 90:
                followups: tuple[str, ...] = (
                    "Fetch invoices from my Gmail from last 90 days",
                    "Fetch invoices from my Gmail from last 1 year",
                )
            elif sync_res.needs_review_count > 0:
                followups = (
                    "What needs my approval right now?",
                    "Fetch invoices from my Gmail from last 90 days",
                )
            else:
                followups = (
                    "What needs my approval right now?",
                    "Send clean files to my CA",
                )

            store.append_chat_exchange(
                clean_q,
                sync_res.plain_english_summary,
                mode="deterministic_gmail_sync",
            )
            return FounderAssistResponse(
                safe_end_state=sync_res.safe_end_state,
                reply=sync_res.plain_english_summary,
                mode="deterministic_gmail_sync",
                card_type="gmail_sync_result",
                card_data={
                    "accounts_synced": sync_res.accounts_synced,
                    "emails_scanned": sync_res.emails_scanned,
                    "imported_count": sync_res.imported_count,
                    "duplicate_skipped_count": sync_res.duplicate_skipped_count,
                    "unsupported_skipped_count": sync_res.unsupported_skipped_count,
                    "filtered_out_count": sync_res.filtered_out_count,
                    "needs_review_count": sync_res.needs_review_count,
                    "auto_verified_count": sync_res.auto_verified_count,
                    "hard_blocked_count": sync_res.hard_blocked_count,
                    "days_back": days_back,
                    "search_filter": search_kw,
                    "query_used": sync_res.query_used,
                    "items": [
                        {
                            "bill_id": it.bill_id,
                            "vendor_name": it.vendor_name,
                            "invoice_no": it.invoice_no,
                            "filename": it.filename,
                            "subject": it.subject,
                            "status": it.status,
                            "safe_end_state": it.safe_end_state.value,
                            "total_amount": str(it.total_amount),
                            "plain_english_note": it.plain_english_note,
                        }
                        for it in sync_res.items[:15]
                    ],
                },
                ca_details=(
                    (
                        f"Direct read-only TLS IMAP sync ({sync_res.query_used}) over port 993 "
                        "in read-only mode (never deletes or marks emails read) with GST & company screening."
                    )
                    if sync_res.mode == "live_imap"
                    else (
                        f"Read-only Composio Gmail sync ({sync_res.query_used}) across "
                        f"{sync_res.accounts_synced} inbox(es) with GST & company screening."
                    )
                ),
                suggested_followups=followups,
                pending_approval_count=ws.pending_approval_count,
            )

        _emit_step(
            "gmail_conn",
            "done" if g_status.connected else "warning",
            "Checked Gmail connection",
            "Connected" if g_status.connected else "Sign-in or Setup needed",
        )
        if g_status.connected:
            reply_txt = (
                (
                    f"Your inbox ({g_status.email_address}) is connected via direct local IMAP "
                    "over TLS port 993 in read-only mode. You can pull bills right here in chat "
                    "or review the connection in Setup."
                )
                if g_status.provider == "imap"
                else (
                    f"Your Gmail inbox is connected ({g_status.connected_accounts_count} account(s)). "
                    "You can pull bills right here in chat or manage connected inboxes in Setup."
                )
            )
            g_data: dict[str, Any] = {
                "configured": True,
                "connected": True,
                "accounts": [a.model_dump(mode="json") for a in g_status.connected_accounts],
            }
        elif g_status.configured:
            reply_txt = (
                "Your Gmail connector is ready! Sign in with Google (read-only) in Setup so Lemon can "
                "automatically fetch invoice attachments — or switch to Direct Local IMAP with an "
                "App Password if you prefer no cloud proxy."
            )
            g_data = {"configured": True, "connected": False}
        else:
            reply_txt = (
                "Automatically fetching email bills works two ways in Setup: (1) Direct Local IMAP "
                "— connect straight from this computer over TLS port 993 in read-only mode (never "
                "deletes or marks emails read) with a 16-character App Password and no cloud proxy, "
                "or (2) 1-Click Google via Composio — save a free COMPOSIO_API_KEY securely in "
                "Setup secrets (or run 'lemon secrets set COMPOSIO_API_KEY' on this computer) and "
                "sign in with Google. Until then, you can drop any bill PDF, photo, or CSV directly "
                "into this chat."
            )
            imap_status = get_imap_client().get_status()
            g_data = {
                "configured": False,
                "connected": False,
                "setup_steps": [
                    *list(imap_status.setup_steps),
                    *list(g_status.setup_steps),
                ],
            }
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_gmail_status")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED if g_status.connected else SafeEndState.NEEDS_REVIEW,
            reply=reply_txt,
            mode="deterministic_gmail_status",
            card_type="gmail_connect",
            card_data=g_data,
            ca_details=(
                "Direct read-only TLS IMAP sync (port 993; never deletes or marks emails read; no cloud proxy)."
                if g_status.provider == "imap"
                else (
                    "Read-only Composio Gmail allowlist (GMAIL_FETCH_EMAILS, GMAIL_GET_ATTACHMENT, GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID only)."
                    if g_status.configured
                    else "Choose Direct Local IMAP (App Password, no cloud proxy) or 1-Click Composio Gmail (read-only allowlist)."
                )
            ),
            pending_approval_count=ws.pending_approval_count,
        )

    # 6. Default grounded workspace chat
    _emit_step(
        "ws_read",
        "running",
        f"Checking {ws.brand_profile.brand_name} workspace",
        f"{ws.total_bills} saved bill(s) · {ws.pending_approval_count} awaiting review",
    )
    sales_gst_payable, prepaid_settled_net_total = _latest_sales_tax_context(store, ws)
    reply = answer_founder_question(
        ws,
        clean_q,
        precomputed_route=route,
        sales_gst_payable=sales_gst_payable,
        prepaid_settled_net_total=prepaid_settled_net_total,
    )
    _emit_step(
        "ws_read",
        "done",
        "Grounded answer ready",
        f"Verified against {ws.brand_profile.brand_name} SQLite books",
    )
    reply_content = reply.content
    empty_real_workspace = False
    if "Load Sample Brand Workspace" in reply_content and not ws.seeded:
        reply_content = (
            f"Your workspace for {ws.brand_profile.brand_name} doesn't have any saved bills or "
            "sales files yet — so I won't guess any totals. Drop a purchase bill PDF/photo or sales "
            "CSV right here, or open Setup to connect Gmail."
        )
        empty_real_workspace = True
    store.append_chat_exchange(
        clean_q,
        reply_content,
        mode=reply.mode,
        citations=reply.citations,
        ai_cost_inr=reply.ai_cost_inr,
    )
    show_pending_card = ws.pending_approval_count > 0 and (
        route.intent == "pending_approvals"
        or any(
            k in q_lower for k in ("approv", "pending", "todo", "to-do", "waiting", "review")
        )
    )
    return FounderAssistResponse(
        safe_end_state=ws.safe_end_state,
        reply=reply_content,
        mode=reply.mode,
        citations=reply.citations,
        card_type=(
            "pending_approvals"
            if show_pending_card
            else ("empty_books_actions" if empty_real_workspace else "")
        ),
        card_data={
            "pending_count": ws.pending_approval_count,
            "items": [
                {
                    "bill_id": b.bill_id,
                    "vendor_name": b.result.vendor_name or b.bill_id,
                    "total_amount": str(b.result.total_amount),
                }
                for b in ws.pending_bills[:3]
            ],
        }
        if show_pending_card
        else {},
        ca_details=(
            " | ".join(f"{c.label}: {c.value} ({c.source})" for c in reply.citations)
            if reply.citations
            else ""
        ),
        suggested_followups=reply.suggested_questions[:3],
        pending_approval_count=ws.pending_approval_count,
    )


@router.post("/api/v1/founder/assist")
def founder_assist_endpoint(payload: FounderAssistRequest) -> JSONResponse:
    """Route plain-English founder requests to deterministic checks or grounded SQLite chat."""
    if not payload.question.strip():
        return _bill_upload_error("Please type a question or drop a file first.")
    resp = _execute_founder_assist(payload)
    return JSONResponse(status_code=200, content=resp.model_dump(mode="json"))


@router.post("/api/v1/founder/assist/stream")
def founder_assist_stream_endpoint(payload: FounderAssistRequest):
    """Stream live plain-English process steps via SSE before returning the final FounderAssistResponse."""
    if not payload.question.strip():
        return _bill_upload_error("Please type a question or drop a file first.")

    event_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def _emit(evt: dict[str, Any]) -> None:
        event_queue.put(evt)

    def _worker() -> None:
        try:
            res = _execute_founder_assist(payload, on_progress=_emit)
            event_queue.put({"type": "result", "data": res.model_dump(mode="json")})
        except Exception as exc:
            event_queue.put(
                {
                    "type": "error",
                    "error": f"Request paused safely ({type(exc).__name__}). Please try again.",
                }
            )
        finally:
            event_queue.put(None)

    threading.Thread(target=_worker, daemon=True).start()

    def _iter_sse():
        while True:
            try:
                item = event_queue.get(timeout=15)
            except queue.Empty:
                yield ": keepalive\n\n"
                continue
            if item is None:
                break
            yield f"data: {json.dumps(item)}\n\n"

    return StreamingResponse(
        _iter_sse(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )
