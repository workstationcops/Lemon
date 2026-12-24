"""Domain FastAPI router: founder endpoints."""
from __future__ import annotations

import json
import queue
import re
import threading
from collections.abc import Callable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse, StreamingResponse


from src.ai.founder_chat import (
    EMPTY_BOOKS_REPLY_START,
    DEFAULT_SUGGESTIONS,
    _advisory_answer,
    answer_founder_question,
    format_inr,
)
from src.ai.answer_parts import day_label, gst_split_lines, month_label
from src.ai.books_answers import CANNOT_SEE_PAYMENT, PAID_RE, return_status_lines
from src.ai.browser_rules import wants_browser
from src.ai.fx_rates import lookup_usd_inr_rate
from src.ai.gateway import AIGateway
from src.ai.intent_decisions import (
    DEFAULT_CLARIFYING_QUESTION,
    is_vague_founder_prompt,
    route_founder_intent,
)
from src.ai.plain_answers import EVERY_THREE_MONTHS, due_answer, small_talk
from src.ai.question_topics import (
    asked_return_period,
    asks_gst_to_pay,
    asks_whether_filed,
    as_one_person,
    suppliers_in,
    without_months,
    is_deadline_question,
)
from src.api.chat_actions import plan_chat_action
from src.api.chat_facts import (
    collect_chat_facts,
    due_date,
    founder_inbox_for,
    month_to_file,
)
from src.db.base import SavedDataUnreadableError
from src.db.store import WorkspaceStore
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
    ChatMonthFacts,
    FounderAssistRequest,
    FounderAssistResponse,
    GmailSyncRequest,
    MultiSlabCheckRequest,
    MultiSlabItemInput,
    SafeEndState,
    WorkspaceStateResponse,
    default_return_period,
    default_today_ist,
)

_NON_PRODUCT_ADVISORY_RE = re.compile(
    r"\b(rent|landlord|lease|warehouse|income\s+tax|itr|gstin|suspend\w*|composition|"
    r"lawyer|advocate|legal|reverse\s+charge|rcm|tds)\b|"
    r"\b(?:claim\w*|credit|itc|input\s+tax).{0,30}\b(?:macbook|laptop|computer|capital\s+goods)\b|"
    r"\b(?:macbook|laptop|computer|capital\s+goods).{0,30}\b(?:claim\w*|credit|itc|input)\b",
    re.IGNORECASE,
)



from src.schemas.gmail import InvoiceKind
from src.api.deps import (
    get_workspace_store,
)

from src.api.routers.bills import (
    _bill_upload_error,
    _get_combined_email_status,
    _run_gmail_sync,
)
from src.api.routers.browser import why_no_browser

router = APIRouter()


def _lookup_usd_inr_rate(as_of: Any) -> Any:
    """Small patchable seam for today's USD-to-INR lookup."""
    return lookup_usd_inr_rate(as_of)


_PAY_FOR_ME_RE = re.compile(
    r"^\s*(?:please\s+|can\s+you\s+(?:please\s+)?)?pay\s+(?:my\s+|the\s+)?gst\b|\bgst\b.*\bfor\s+me\b"
)


def is_gst_payable_question(question: str) -> bool:
    """True only for questions asking how much GST the founder must pay."""
    return asks_gst_to_pay(question) and _advisory_answer(question) is None


def _gst_to_pay_ca_details(period: str, card_data: dict[str, str]) -> str:
    return (
        f"GSTR-3B {period} rows: Table 3.1(a) GST on sales "
        f"Rs {card_data.get('gst_on_sales', '0.00')}; "
        f"Table 4(A)(5) GST credit from bills used "
        f"Rs {card_data.get('gst_credit_from_bills', '0.00')}; "
        f"Table 3.1(d) reverse-charge GST paid in cash "
        f"Rs {card_data.get('rcm_cash_payable', '0.00')} "
        "(claimed back in Table 4(A)(2) for imported services or Table 4(A)(3) "
        "for domestic reverse charge); "
        f"Net cash payable Rs {card_data.get('total_cash_payable', '0.00')}; "
        "GSTR-3B is normally due on the 20th of the next month."
    )


def _gst_to_pay_facts(
    store: WorkspaceStore, question: str, *, today: date
) -> ChatMonthFacts | None:
    """The month's facts when the question asks how much GST to pay, else None."""
    if not is_gst_payable_question(question):
        return None
    return collect_chat_facts(store, question, today=today, gst_to_pay=True)


def gst_to_pay_answer(
    facts: ChatMonthFacts, question: str = ""
) -> tuple[str, dict[str, str]]:
    """The GST to pay of the facts' month, from the compiled GSTR-3B cash utilization."""
    period = facts.period
    label = month_label(period)
    figures = facts.return_figures
    if facts.return_error:
        return (
            f"I couldn't work out the GST for {label} yet because {facts.return_error} "
            "Open Money & Tax to check.",
            {"return_period": period},
        )
    if figures is None or not figures.has_sales:
        return (
            f"No sales are saved for {label} yet, so I can't tell you the GST for that "
            "month. Upload your Shopify file first.",
            {"return_period": period},
        )
    lines = [facts.month_note] if facts.month_note else []
    asked = as_one_person(question)
    if PAID_RE.search(asked):
        lines.insert(0, CANNOT_SEE_PAYMENT)
    elif _PAY_FOR_ME_RE.search(asked):
        lines.insert(0, "Lemon cannot pay it for you. You pay it on the GST portal.")
    lines += [
        f"For {label} you need to pay {format_inr(figures.gst_to_pay)} GST.",
        f"- GST on your sales: {format_inr(figures.gst_on_sales)}",
        f"- Less GST credit from your bills: {format_inr(figures.credit_used)}",
    ]
    if figures.self_paid_gst > Decimal("0.00"):
        lines.append(
            "- GST you pay yourself on foreign or unregistered suppliers: "
            f"{format_inr(figures.self_paid_gst)}. You claim it back in the same return."
        )
    if figures.self_paid_waiting > Decimal("0.00"):
        lines.append(
            f"- Not counted yet: {format_inr(figures.self_paid_waiting)} GST on bills that wait "
            "in To-Do. Once you confirm them you pay it yourself and claim it back in the same "
            "return."
        )
    lines += gst_split_lines(figures, question)
    lines.append("GSTR-3B is normally due on the 20th of the next month.")
    excluded_orders = max(0, figures.orders_total - figures.orders_included)
    if excluded_orders > 0:
        are = "is" if excluded_orders == 1 else "are"
        lines.append(
            f"This can still change: {excluded_orders} of {figures.orders_total} orders {are} "
            "not in it yet. Open Money & Tax to check."
        )
    elif figures.state != SafeEndState.AUTO_VERIFIED:
        lines.append(
            "This can still change, because something still needs a check. "
            "Open Money & Tax to see it."
        )
    card_data: dict[str, str] = {
        "return_period": period,
        "total_cash_payable": str(figures.gst_to_pay),
        "gst_on_sales": str(figures.gst_on_sales),
        "gst_credit_from_bills": str(figures.credit_used),
        "rcm_cash_payable": str(figures.self_paid_gst),
        "orders_total_count": str(figures.orders_total),
        "orders_included_count": str(figures.orders_included),
    }
    return "\n".join(lines), card_data


def _filing_steps(facts: ChatMonthFacts) -> str:
    """Where the month's return stands, then the four steps with that month's dates."""
    steps = [
        "Clear what To-Do lists.",
        "Check your supplier bills against your GST credit file (GSTR-2B).",
    ]
    for form, words in (
        ("gstr1", "File GSTR-1"),
        ("gstr3b", "Pay your GST and file GSTR-3B"),
    ):
        due = due_date(form, facts.period)
        passed = " That date has passed." if due < facts.today else ""
        steps.append(f"{words} by {day_label(due)}.{passed}")
    return "\n".join(
        [
            *return_status_lines(facts),
            f"To close {month_label(facts.period)}:",
            *[f"{number}. {step}" for number, step in enumerate(steps, start=1)],
            EVERY_THREE_MONTHS,
        ]
    )


def _chat_workspace(store: WorkspaceStore) -> WorkspaceStateResponse:
    """The saved books, with the open supplier reminders of every month like on To-Do."""
    ws = store.get_workspace_state()
    newest = ws.latest_gstr2b_recon
    if newest is None:
        return ws
    checks = store.list_gstr2b_months(company_id=ws.active_company_id)
    all_months = newest.model_copy(
        update={
            "whatsapp_nudges": tuple(
                nudge for check in checks for nudge in check.whatsapp_nudges
            ),
            "at_risk_itc_missing_or_mismatch": sum(
                (check.at_risk_itc_missing_or_mismatch for check in checks), Decimal("0.00")
            ),
        }
    )
    return ws.model_copy(update={"latest_gstr2b_recon": all_months})


@router.post("/api/v1/chat/ask")
def ask_founder_chat_endpoint(payload: ChatAskRequest) -> JSONResponse:
    """Answer a plain-English founder question grounded in saved SQLite numbers and persist chat."""
    clean_question = payload.question.strip()
    if not clean_question:
        return _bill_upload_error("Please enter a plain-English question first.")
    store = get_workspace_store()
    ws = _chat_workspace(store)
    today = default_today_ist()
    pay_facts = _gst_to_pay_facts(store, clean_question, today=today)
    if pay_facts is not None:
        pay_reply_text, _pay_card_data = gst_to_pay_answer(pay_facts, clean_question)
        user_msg, asst_msg = store.append_chat_exchange(
            clean_question, pay_reply_text, mode="deterministic_gst_to_pay"
        )
        state = pay_facts.state
    else:
        route = route_founder_intent(clean_question)
        reply = answer_founder_question(
            ws,
            clean_question,
            precomputed_route=route,
            facts=collect_chat_facts(
                store,
                clean_question,
                today=today,
                routed_intent=route.intent if route.accepted else None,
            ),
        )
        user_msg, asst_msg = store.append_chat_exchange(
            clean_question,
            reply.content,
            mode=reply.mode,
            citations=reply.citations,
            ai_cost_inr=reply.ai_cost_inr,
        )
        state = reply.safe_end_state or ws.safe_end_state
    resp_model = ChatAskResponse(
        safe_end_state=state,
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
    selected_month: str | None = None,
) -> JSONResponse:
    """Return the To-Do list and the snapshot in plain words.

    Without ``return_period`` it covers every month with open problems, and always the month
    that is selected on screen. With it, only that month.
    """
    try:
        inbox = founder_inbox_for(
            get_workspace_store(),
            company_id=company_id,
            return_period=return_period,
            selected_month=selected_month,
        )
    except ValueError as exc:
        return _bill_upload_error(str(exc))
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


_GMAIL_CARD_ORDER = {"imported": 0, "sales_found": 1, "not_read": 2, "skipped_other_month": 3}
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
        "connected",
        "mails",
        "mailbox",
        "every",
        "each",
        "both",
        "only",
        "just",
        "give",
        "bring",
        "need",
        "want",
        "gst",
        "tax",
        "file",
        "files",
        "filing",
        "return",
        "related",
        "regarding",
        "applicable",
        "regardless",
        "company",
        "business",
        "is",
        "are",
        "was",
        "were",
        "dated",
        "current",
        "previous",
        "quarter",
        "purchase",
        "purchases",
        "expense",
        "expenses",
        "sale",
        "sales",
        "outward",
        "inward",
        "customer",
        "customers",
        "vendors",
        "vendor",
        "supplier",
        "suppliers",
        "between",
        "since",
        "until",
        "till",
        "q1",
        "q2",
        "q3",
        "q4",
        "fy",
        "financial",
        "so",
        "far",
        "and",
        "or",
    }
)

_MONTH_WORD_MAP: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}
_MONTH_WORD_ALT = "|".join(sorted(_MONTH_WORD_MAP, key=len, reverse=True))
_ISO_RANGE_RE = re.compile(
    r"\b(?:between|from)?\s*(\d{4}-\d{2}-\d{2})\s*(?:to|and|until|till|-|–)\s*(\d{4}-\d{2}-\d{2})\b",
    re.I,
)
_DMY_RANGE_RE = re.compile(
    rf"\b(?:between|from)?\s*(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_WORD_ALT})(?:\s+(\d{{4}}))?"
    rf"\s*(?:to|and|until|till|-|–)\s*(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_WORD_ALT})(?:\s+(\d{{4}}))?\b",
    re.I,
)
_MDY_RANGE_RE = re.compile(
    rf"\b(?:between|from)?\s*({_MONTH_WORD_ALT})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?"
    rf"\s*(?:to|and|until|till|-|–)\s*({_MONTH_WORD_ALT})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(\d{{4}}))?\b",
    re.I,
)
_SINCE_ISO_RE = re.compile(r"\bsince\s+(\d{4}-\d{2}-\d{2})\b", re.I)
_SINCE_DMY_RE = re.compile(
    rf"\bsince\s+(\d{{1,2}})(?:st|nd|rd|th)?\s+({_MONTH_WORD_ALT})(?:\s+(\d{{4}}))?\b",
    re.I,
)
_QUARTER_RE = re.compile(
    r"\b(q[1-4])(?:\s+(?:fy\s*)?(\d{2,4})(?:\s*[-/]\s*(\d{2,4}))?)?\b",
    re.I,
)
_FY_RE = re.compile(r"\bfy\s*(\d{2,4})\s*[-/]\s*(\d{2,4})\b", re.I)


def _safe_date_parts(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _resolve_missing_year(month: int, today: date) -> int:
    return today.year - 1 if month > today.month else today.year


def _quarter_bounds(fy_start: int, q_num: int) -> tuple[date, date, str]:
    if q_num == 1:
        return date(fy_start, 4, 1), date(fy_start, 6, 30), f"Q1 (Apr–Jun {fy_start})"
    if q_num == 2:
        return date(fy_start, 7, 1), date(fy_start, 9, 30), f"Q2 (Jul–Sep {fy_start})"
    if q_num == 3:
        return date(fy_start, 10, 1), date(fy_start, 12, 31), f"Q3 (Oct–Dec {fy_start})"
    return date(fy_start + 1, 1, 1), date(fy_start + 1, 3, 31), f"Q4 (Jan–Mar {fy_start + 1})"


def _shift_return_period(period: str, delta_months: int) -> str:
    month, year = int(period[:2]), int(period[2:])
    total = year * 12 + (month - 1) + delta_months
    return f"{(total % 12) + 1:02d}{total // 12}"


def _short_day(d: date) -> str:
    return f"{d.day} {d.strftime('%b %Y')}"


def _extract_gmail_fetch_window(
    clean_q: str, *, today: date
) -> tuple[int, str, date | None, date | None, str, str]:
    """Return (days_back, return_period, date_from, date_to, period_label, text_without_dates)."""
    q_lower = clean_q.lower()
    fallback_days = _extract_gmail_days_back(q_lower)

    # 1. Explicit date ranges
    iso_m = _ISO_RANGE_RE.search(clean_q)
    if iso_m:
        try:
            d1 = date.fromisoformat(iso_m.group(1))
            d2 = date.fromisoformat(iso_m.group(2))
        except ValueError:
            d1, d2 = None, None
        if d1 and d2:
            if d1 > d2:
                d1, d2 = d2, d1
            stripped = f"{clean_q[:iso_m.start()]} {clean_q[iso_m.end():]}"
            days = max(1, min((today - d1).days + 4, 365))
            return days, "", d1, d2, f"{_short_day(d1)} – {_short_day(d2)}", stripped

    dmy_m = _DMY_RANGE_RE.search(clean_q)
    if dmy_m:
        day1, m1_s, y1_s, day2, m2_s, y2_s = dmy_m.groups()
        m1, m2 = _MONTH_WORD_MAP[m1_s.lower()], _MONTH_WORD_MAP[m2_s.lower()]
        y2 = int(y2_s) if y2_s else _resolve_missing_year(m2, today)
        y1 = int(y1_s) if y1_s else (y2 - 1 if m1 > m2 else y2)
        d1 = _safe_date_parts(y1, m1, int(day1))
        d2 = _safe_date_parts(y2, m2, int(day2))
        if d1 and d2:
            if d1 > d2:
                d1, d2 = d2, d1
            stripped = f"{clean_q[:dmy_m.start()]} {clean_q[dmy_m.end():]}"
            days = max(1, min((today - d1).days + 4, 365))
            return days, "", d1, d2, f"{_short_day(d1)} – {_short_day(d2)}", stripped

    mdy_m = _MDY_RANGE_RE.search(clean_q)
    if mdy_m:
        m1_s, day1, y1_s, m2_s, day2, y2_s = mdy_m.groups()
        m1, m2 = _MONTH_WORD_MAP[m1_s.lower()], _MONTH_WORD_MAP[m2_s.lower()]
        y2 = int(y2_s) if y2_s else _resolve_missing_year(m2, today)
        y1 = int(y1_s) if y1_s else (y2 - 1 if m1 > m2 else y2)
        d1 = _safe_date_parts(y1, m1, int(day1))
        d2 = _safe_date_parts(y2, m2, int(day2))
        if d1 and d2:
            if d1 > d2:
                d1, d2 = d2, d1
            stripped = f"{clean_q[:mdy_m.start()]} {clean_q[mdy_m.end():]}"
            days = max(1, min((today - d1).days + 4, 365))
            return days, "", d1, d2, f"{_short_day(d1)} – {_short_day(d2)}", stripped

    since_iso = _SINCE_ISO_RE.search(clean_q)
    if since_iso:
        try:
            d1 = date.fromisoformat(since_iso.group(1))
        except ValueError:
            d1 = None
        if d1:
            d2 = max(today, d1)
            stripped = f"{clean_q[:since_iso.start()]} {clean_q[since_iso.end():]}"
            days = max(1, min((today - d1).days + 4, 365))
            return days, "", d1, d2, f"since {_short_day(d1)}", stripped

    since_dmy = _SINCE_DMY_RE.search(clean_q)
    if since_dmy:
        day1, m1_s, y1_s = since_dmy.groups()
        m1 = _MONTH_WORD_MAP[m1_s.lower()]
        y1 = int(y1_s) if y1_s else _resolve_missing_year(m1, today)
        d1 = _safe_date_parts(y1, m1, int(day1))
        if d1:
            d2 = max(today, d1)
            stripped = f"{clean_q[:since_dmy.start()]} {clean_q[since_dmy.end():]}"
            days = max(1, min((today - d1).days + 4, 365))
            return days, "", d1, d2, f"since {_short_day(d1)}", stripped

    # 2. GST Quarter (Q1 Apr-Jun, Q2 Jul-Sep, Q3 Oct-Dec, Q4 Jan-Mar)
    current_fy_start = today.year if today.month >= 4 else today.year - 1
    q_m = _QUARTER_RE.search(clean_q)
    if q_m:
        q_num = int(q_m.group(1)[1])
        yr_raw, end_raw = q_m.group(2), q_m.group(3)
        if yr_raw and end_raw:
            fy_start = int(yr_raw) if len(yr_raw) == 4 else 2000 + int(yr_raw)
        elif yr_raw:
            cal_year = int(yr_raw) if len(yr_raw) == 4 else 2000 + int(yr_raw)
            fy_start = cal_year - 1 if q_num == 4 else cal_year
        else:
            fy_start = current_fy_start
            cand_start, _, _ = _quarter_bounds(fy_start, q_num)
            if cand_start > today:
                fy_start -= 1
        d1, d2, label = _quarter_bounds(fy_start, q_num)
        d2 = min(d2, today) if d1 <= today else d2
        stripped = f"{clean_q[:q_m.start()]} {clean_q[q_m.end():]}"
        days = max(1, min((today - d1).days + 4, 365))
        return days, "", d1, d2, label, stripped

    if re.search(r"\b(?:this|current)\s+quarter(?:'s)?\b", q_lower):
        q_num = {4: 1, 5: 1, 6: 1, 7: 2, 8: 2, 9: 2, 10: 3, 11: 3, 12: 3, 1: 4, 2: 4, 3: 4}[
            today.month
        ]
        d1, d2, label = _quarter_bounds(current_fy_start, q_num)
        d2 = min(d2, today)
        stripped = re.sub(r"\b(?:this|current)\s+quarter(?:'s)?\b", " ", clean_q, flags=re.I)
        days = max(1, min((today - d1).days + 4, 365))
        return days, "", d1, d2, label, stripped

    if re.search(r"\b(?:last|previous)\s+quarter(?:'s)?\b", q_lower):
        cur_q = {4: 1, 5: 1, 6: 1, 7: 2, 8: 2, 9: 2, 10: 3, 11: 3, 12: 3, 1: 4, 2: 4, 3: 4}[
            today.month
        ]
        prev_q, prev_fy = (4, current_fy_start - 1) if cur_q == 1 else (cur_q - 1, current_fy_start)
        d1, d2, label = _quarter_bounds(prev_fy, prev_q)
        stripped = re.sub(r"\b(?:last|previous)\s+quarter(?:'s)?\b", " ", clean_q, flags=re.I)
        days = max(1, min((today - d1).days + 4, 365))
        return days, "", d1, d2, label, stripped

    # 3. Financial Year
    fy_m = _FY_RE.search(clean_q)
    if fy_m:
        y1_s = fy_m.group(1)
        fy_start = int(y1_s) if len(y1_s) == 4 else 2000 + int(y1_s)
        d1 = date(fy_start, 4, 1)
        d2 = min(date(fy_start + 1, 3, 31), today) if d1 <= today else date(fy_start + 1, 3, 31)
        stripped = f"{clean_q[:fy_m.start()]} {clean_q[fy_m.end():]}"
        days = max(1, min((today - d1).days + 4, 365))
        return days, "", d1, d2, f"FY {fy_start}-{str(fy_start + 1)[-2:]}", stripped

    if re.search(r"\b(?:this|current)\s+(?:financial\s+year|fy)\b", q_lower):
        d1 = date(current_fy_start, 4, 1)
        d2 = min(date(current_fy_start + 1, 3, 31), today)
        stripped = re.sub(
            r"\b(?:this|current)\s+(?:financial\s+year|fy)\b", " ", clean_q, flags=re.I
        )
        days = max(1, min((today - d1).days + 4, 365))
        return days, "", d1, d2, f"FY {current_fy_start}-{str(current_fy_start + 1)[-2:]}", stripped

    if re.search(r"\b(?:last|previous)\s+(?:financial\s+year|fy)\b", q_lower):
        prev_fy = current_fy_start - 1
        d1, d2 = date(prev_fy, 4, 1), date(prev_fy + 1, 3, 31)
        stripped = re.sub(
            r"\b(?:last|previous)\s+(?:financial\s+year|fy)\b", " ", clean_q, flags=re.I
        )
        days = max(1, min((today - d1).days + 4, 365))
        return days, "", d1, d2, f"FY {prev_fy}-{str(prev_fy + 1)[-2:]}", stripped

    # 4. Named month / explicit filing month / this month / last month
    named_month = asked_return_period(clean_q, today=today, default="")
    if named_month:
        m_num, y_num = int(named_month[:2]), int(named_month[2:])
        start_dt = date(y_num, m_num, 1)
        days = max(1, min((today - start_dt).days + 4, 365))
        return days, named_month, None, None, month_label(named_month), clean_q

    if re.search(
        r"\b(?:(?:this|current)\s+)?filing\s+month\b|\bfor\s+(?:the\s+|this\s+)?gst\s+filing\b",
        q_lower,
    ):
        rp = month_to_file(today)
        m_num, y_num = int(rp[:2]), int(rp[2:])
        days = max(1, min((today - date(y_num, m_num, 1)).days + 4, 365))
        return days, rp, None, None, f"{month_label(rp)} (filing month)", clean_q

    if re.search(r"\b(?:this|current)\s+month\b", q_lower):
        rp = default_return_period(today)
        days = max(1, min(today.day + 4, 365))
        return days, rp, None, None, month_label(rp), clean_q

    if re.search(r"\b(?:last|previous)\s+month\b", q_lower):
        rp = _shift_return_period(default_return_period(today), -1)
        m_num, y_num = int(rp[:2]), int(rp[2:])
        days = max(1, min((today - date(y_num, m_num, 1)).days + 4, 365))
        return days, rp, None, None, month_label(rp), clean_q

    # 5. Relative lookback or bare calendar-independent default (30 days)
    return fallback_days, "", None, None, f"last {fallback_days} days", clean_q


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


_ASKS_FOR_SALES_RE = re.compile(r"\b(?:sales?|outward|customers?)\s+(?:gst\s+|tax\s+)*(?:invoices?|bills?)\b")
_ASKS_FOR_PURCHASES_RE = re.compile(r"\b(?:purchases?|suppliers?|vendors?|expenses?|inward)\b")


def _asked_invoice_kind(q_lower: str) -> InvoiceKind:
    """Purchase bills unless the question names sales invoices, or both."""
    both = re.search(r"\bsales?\s*(?:and|or|&|,|/|\+)\s*purchases?\b", q_lower)
    if both or (_ASKS_FOR_SALES_RE.search(q_lower) and _ASKS_FOR_PURCHASES_RE.search(q_lower)):
        return "any"
    return "sales" if _ASKS_FOR_SALES_RE.search(q_lower) else "purchase"


def _extract_gmail_search_keyword(clean_q: str) -> str:
    stripped = re.sub(
        r"\b(?:last|past|for|in)?\s*\d+\s*(?:days?|d|weeks?|months?|years?)\b",
        " ",
        without_months(clean_q),
        flags=re.I,
    )
    cleaned = re.sub(r"[^a-zA-Z0-9\s._@-]+", " ", stripped)
    tokens = [
        tok
        for tok in cleaned.split()
        if len(tok) >= 2 and not tok.isdigit() and tok.lower() not in _GMAIL_SEARCH_STOPWORDS
    ]
    return " ".join(tokens[:4])[:80]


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
    ws = _chat_workspace(store)
    q_lower = clean_q.lower()
    _emit_step("understand", "done", "Understood your request", clean_q[:100])

    talk = small_talk(clean_q, ai_is_off=AIGateway().offline_mode)
    if talk is not None:
        store.append_chat_exchange(clean_q, talk, mode="deterministic_small_talk")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            reply=talk,
            mode="deterministic_small_talk",
            suggested_followups=DEFAULT_SUGGESTIONS[:3],
            pending_approval_count=ws.pending_approval_count,
        )

    if wants_browser(clean_q):
        reason, why_not = why_no_browser()
        # Without AI or a browser, the step by step guide still helps on government websites.
        has_guide = re.search(r"\b(gst|udyam|msme|trademark|mca|gov|government)\b", q_lower)
        if not reason or not has_guide:
            _emit_step("browser", "warning" if reason else "done", "Using a website", why_not)
            if reason:
                store.append_chat_exchange(clean_q, why_not, mode="browser_task")
            # When it starts, the finished answer is what goes into the chat history.
            return FounderAssistResponse(
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                reply=why_not,
                mode="browser_task",
                card_type="browser_task",
                card_data={"goal": clean_q, "reason": reason},
                pending_approval_count=ws.pending_approval_count,
            )

    planned_action = plan_chat_action(
        clean_q,
        store=store,
        ws=ws,
        today=default_today_ist(),
    )
    if planned_action is not None:
        _emit_step(
            "action_plan",
            "done" if planned_action.safe_end_state == SafeEndState.AUTO_VERIFIED else "warning",
            "Prepared 1-click preview",
            "Review and confirm below",
        )
        store.append_chat_exchange(
            clean_q,
            planned_action.reply,
            mode=planned_action.mode,
        )
        return planned_action

    route = route_founder_intent(clean_q)
    advisory_text = _advisory_answer(clean_q)
    suppliers = tuple(
        bill.result.vendor_name for bill in (*ws.pending_bills, *ws.verified_bills)
    )
    should_clarify = (
        route.used_decisions
        and route.needs_clarification
        and route.reason == "clarify_selected"
        and is_vague_founder_prompt(clean_q, suppliers)
        and advisory_text is None
    )
    if (
        not should_clarify
        and not route.accepted
        and is_vague_founder_prompt(clean_q, suppliers)
        and advisory_text is None
    ):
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
            "Checked GST and TDS due dates",
            "GSTR-1 11th · GSTR-3B 20th · TDS 7th",
        )
        today = default_today_ist()
        dated = collect_chat_facts(store, clean_q, today=today)
        due_text = due_answer(clean_q, dated.due_dates, today)
        store.append_chat_exchange(clean_q, due_text, mode="deterministic_deadlines")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            reply=due_text,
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
        _emit_step("gstin", "running", f"Checking GST number {gstin_val}", "")
        g_res = validate_gstin(gstin_val)
        format_ok = bool(g_res.valid)
        if format_ok:
            state_label = g_res.state_name or g_res.state_code or "state checked"
            _emit_step("gstin", "done", f"Checked GSTIN format {gstin_val}", state_label)
            reply_txt = (
                f"{gstin_val}: GSTIN format looks right ({state_label}) — check gst.gov.in "
                "to confirm it is active before claiming input tax credit."
            )
        else:
            fail_reason = g_res.error or "One of its letters or digits is wrong."
            _emit_step("gstin", "warning", f"{gstin_val} is not right", fail_reason)
            reply_txt = (
                f"{gstin_val} is not a valid GST number. {fail_reason} Ask your supplier for the "
                "right number before you book the bill."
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
        fx_is_live = False
        try:
            quote = _lookup_usd_inr_rate(default_today_ist())
            if bool(getattr(quote, "is_live_reference", False)):
                quoted_rate = Decimal(str(getattr(quote, "rate", quote))).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                if quoted_rate.is_finite() and quoted_rate > Decimal("0.00"):
                    fx_rate = quoted_rate
                    fx_is_live = True
        except Exception:
            fx_rate = Decimal("85.00")
            fx_is_live = False
        if usd_val > Decimal("0.00") and usd_val <= Decimal("1000000.00"):
            _emit_step("rcm", "running", f"Computing 18% Reverse Charge on ${usd_val}", "Using exact Decimal rupee arithmetic")
            rcm_tax = compute_rcm_igst(usd_val, fx_rate)
            inr_val = (usd_val * fx_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            _emit_step("rcm", "done", "Computed RCM tax pass-through", f"₹{rcm_tax} payable & claimable back (net ₹0)")
            if fx_is_live:
                rate_phrase = f"at today's rate of {format_inr(fx_rate)}"
            else:
                rate_phrase = (
                    f"at an example rate of {format_inr(fx_rate)}, because today's "
                    "rate could not be looked up"
                )
            reply_txt = (
                f"A ${usd_val} foreign software bill is about {format_inr(inr_val)} "
                f"{rate_phrase}. You pay {format_inr(rcm_tax)} GST on it yourself and "
                "claim the same amount back, so it costs you nothing extra. On a real "
                "bill Lemon uses the rate of the bill's date."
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
                    "fx_is_live": fx_is_live,
                    "inr_value": str(inr_val),
                    "rcm_igst_18": str(rcm_tax),
                },
                ca_details=(
                    f"18% Reverse Charge IGST under Sec 5(3) IGST Act: report ₹{rcm_tax} in "
                    f"GSTR-3B Table 3.1(d) and claim ₹{rcm_tax} ITC in Table 4(A)(2)."
                ),
                suggested_followups=(
                    "Can I claim GST on our team lunch bill?",
                    "What needs my approval right now?",
                ),
                pending_approval_count=ws.pending_approval_count,
            )

    # 3. Price / Discount / Coupon Cliff check
    product_words = without_months(clean_q)
    asks_tax_product_fallback = bool(
        routed_intent in {None, "product_gst_rate_hsn", "gst_credit_and_payable"}
        and re.search(r"\b(?:gst|tax)\b", q_lower)
        and not _NON_PRODUCT_ADVISORY_RE.search(q_lower)
        and not suppliers_in(clean_q, suppliers)
        and match_hsn_products(product_words, search_hsn_catalog())[0]
    )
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
    } and (
        routed_intent == "product_gst_rate_hsn"
        or has_price_keyword
        or asks_tax_product_fallback
    )
    if has_price_intent:
        extracted = _extract_price_and_discount(clean_q)
        if extracted is not None:
            mrp, disc_amt, disc_pct = extracted
            buyer_state = ws.brand_profile.brand_state if "same state" in q_lower else "KA"
            matched_entries, product_prompt = match_hsn_products(
                product_words, search_hsn_catalog()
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
        and (_looks_like_product_rate_question(product_words) or asks_tax_product_fallback)
    ):
        kw = re.sub(
            r"\b(what|is|the|hsn|code|gst|tax|rate|slab|for|on|of|a|an|in|india|"
            r"pe|ka|ki|ke|mein|me|hai|hota|kya|aur|product)\b",
            " ",
            product_words,
        )
        kw = re.sub(r"\b[0-9]+(?:\.[0-9]+)?\b", " ", kw)
        kw_clean = " ".join(kw.split()).strip(" ?!.")
        _emit_step("hsn", "running", f"Looking up GST 2.0 HSN rate for '{kw_clean}'", "")
        matches, question_prompt = match_hsn_products(product_words, search_hsn_catalog())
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
            for k in (
                "send to ca", "send clean files", "tally", "zoho", "ca pack", "export for ca",
                "give my books to", "books to my ca",
            )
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
            "Pick a format below, or open Setup, then My CA / CS, to download."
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
    if not asks_whether_filed(clean_q) and (
        routed_intent == "monthly_gst_filing"
        or (
            routed_intent is None
            and _asks_to_file_gst_return(q_lower)
            and not has_vendor_filing_question
        )
    ):
        _emit_step(
            "filing",
            "done",
            "Prepared Monthly Filing workflow",
            "GSTR-1 by 11th · GSTR-3B by 20th",
        )
        today = default_today_ist()
        # A month the founder names, else the month to file; the sample keeps its own month.
        filing_period = asked_return_period(clean_q, today=today, default="")
        if not filing_period and not ws.seeded:
            filing_period = month_to_file(today)
        filing_facts = collect_chat_facts(
            store, clean_q, today=today, period=filing_period
        )
        reply_txt = _filing_steps(filing_facts)
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_shortcut")
        return FounderAssistResponse(
            safe_end_state=filing_facts.state,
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
            today_ist = default_today_ist()
            (
                days_back,
                asked_month,
                date_from,
                date_to,
                period_label,
                kw_source,
            ) = _extract_gmail_fetch_window(clean_q, today=today_ist)
            search_kw = _extract_gmail_search_keyword(kw_source)
            asked_kind = _asked_invoice_kind(q_lower)
            filing_period = month_to_file(today_ist)
            current_period = default_return_period(today_ist)
            prev_period = _shift_return_period(filing_period, -1)
            _emit_step(
                "gmail_conn",
                "done",
                (
                    f"Connected to {g_status.email_address}"
                    if g_status.provider == "imap"
                    else "Connected to your Gmail"
                ),
                f"Period: {period_label}" + (f" · Filter: {search_kw}" if search_kw else ""),
            )
            sync_res = _run_gmail_sync(
                GmailSyncRequest(
                    days_back=days_back,
                    custom_query=search_kw,
                    invoice_kind=asked_kind,
                    return_period=asked_month,
                    date_from=date_from,
                    date_to=date_to,
                    demo_mode=False,
                    save_to_workspace=True,
                    provider="imap" if g_status.provider == "imap" else "auto",
                ),
                on_progress=on_progress,
            )
            sync_reply = sync_res.plain_english_summary
            if search_kw and sync_res.emails_scanned == 0:
                sync_reply = f"No email with a file mentions \"{search_kw}\". {sync_reply}"
            ws = _chat_workspace(store)
            filing_label = month_label(filing_period)
            if sync_res.needs_review_count > 0:
                followups: tuple[str, ...] = (
                    "What needs my approval right now?",
                    "Fetch this quarter's bills from Gmail",
                )
            elif asked_month == filing_period:
                followups = (
                    f"Fetch {month_label(prev_period)} bills from Gmail",
                    "Fetch this quarter's bills from Gmail",
                    "What needs my approval right now?",
                )
            else:
                followups = (
                    f"Fetch {filing_label} GST bills from Gmail",
                    "Fetch this quarter's bills from Gmail",
                    "What needs my approval right now?",
                )

            store.append_chat_exchange(
                clean_q,
                sync_reply,
                mode="deterministic_gmail_sync",
            )
            return FounderAssistResponse(
                safe_end_state=sync_res.safe_end_state,
                reply=sync_reply,
                mode="deterministic_gmail_sync",
                card_type="gmail_sync_result",
                card_data={
                    "accounts_synced": sync_res.accounts_synced,
                    "emails_scanned": sync_res.emails_scanned,
                    "imported_count": sync_res.imported_count,
                    "duplicate_skipped_count": sync_res.duplicate_skipped_count,
                    "unsupported_skipped_count": sync_res.unsupported_skipped_count,
                    "filtered_out_count": sync_res.filtered_out_count,
                    "other_month_count": sync_res.other_month_count,
                    "sales_found_count": sync_res.sales_found_count,
                    "not_read_count": sync_res.not_read_count,
                    "pictures_left_out_count": sync_res.pictures_left_out_count,
                    "needs_review_count": sync_res.needs_review_count,
                    "auto_verified_count": sync_res.auto_verified_count,
                    "hard_blocked_count": sync_res.hard_blocked_count,
                    "days_back": sync_res.days_back,
                    "date_from": sync_res.date_from.isoformat() if sync_res.date_from else "",
                    "date_to": sync_res.date_to.isoformat() if sync_res.date_to else "",
                    "return_period": asked_month,
                    "period_label": period_label,
                    "invoice_kind": asked_kind,
                    "filing_month_label": filing_label,
                    "current_month_label": month_label(current_period),
                    "prev_month_label": month_label(prev_period),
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
                        # The bills first: they are what was asked for.
                        for it in sorted(
                            sync_res.items,
                            key=lambda it: _GMAIL_CARD_ORDER.get(it.status, len(_GMAIL_CARD_ORDER)),
                        )[:30]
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
            inboxes = g_status.connected_accounts_count
            reply_txt = (
                (
                    f"Your inbox ({g_status.email_address}) is connected. Lemon only reads it. "
                    "You can bring in bills right here in chat."
                )
                if g_status.provider == "imap"
                else (
                    ("Your Gmail inbox is connected. " if inboxes == 1
                     else f"{inboxes} Gmail inboxes are connected. ")
                    + "You can pull bills right here in chat, or add another Gmail."
                )
            )
            today_ist = default_today_ist()
            g_data: dict[str, Any] = {
                "configured": True,
                "connected": True,
                "filing_month_label": month_label(month_to_file(today_ist)),
                "current_month_label": month_label(default_return_period(today_ist)),
                "accounts": [a.model_dump(mode="json") for a in g_status.connected_accounts],
            }
        else:
            reply_txt = (
                "Lemon can bring PDF and photo bills from your email. Press Connect Gmail and "
                "choose your account. You can add more than one. Lemon only reads your emails and "
                "never deletes them. For Zoho, Outlook or an app password, open Setup, then "
                'Connected Accounts, and look for "Bills from your email". Until then, drop any '
                "bill here."
            )
            g_data = {"configured": g_status.configured, "connected": False}
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_gmail_status")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED if g_status.connected else SafeEndState.NEEDS_REVIEW,
            reply=reply_txt,
            mode="deterministic_gmail_status",
            card_type="gmail_connect",
            card_data=g_data,
            ca_details=(
                "Lemon only reads your emails: it never deletes them or marks them as read."
            ),
            pending_approval_count=ws.pending_approval_count,
        )

    # 5c. "How much GST do I owe?" answers the real compiled amount to pay.
    today = default_today_ist()
    pay_facts = _gst_to_pay_facts(store, clean_q, today=today)
    if pay_facts is not None:
        pay_reply_text, pay_card_data = gst_to_pay_answer(pay_facts, clean_q)
        _emit_step(
            "gst_to_pay",
            "done",
            "Checked your GST to pay",
            f"Period {pay_card_data.get('return_period', '')}",
        )
        store.append_chat_exchange(
            clean_q, pay_reply_text, mode="deterministic_gst_to_pay"
        )
        return FounderAssistResponse(
            safe_end_state=pay_facts.state,
            reply=pay_reply_text,
            mode="deterministic_gst_to_pay",
            card_type="",
            card_data=pay_card_data,
            ca_details=_gst_to_pay_ca_details(
                pay_card_data.get("return_period", ""), pay_card_data
            ),
            suggested_followups=DEFAULT_SUGGESTIONS,
            pending_approval_count=ws.pending_approval_count,
        )

    # 6. Default grounded workspace chat
    _emit_step(
        "ws_read",
        "running",
        f"Checking {ws.brand_profile.brand_name} workspace",
        f"{ws.total_bills} saved bill(s) · {ws.pending_approval_count} awaiting review",
    )
    reply = answer_founder_question(
        ws,
        clean_q,
        precomputed_route=route,
        facts=collect_chat_facts(
            store,
            clean_q,
            today=today,
            routed_intent=route.intent if route.accepted else None,
        ),
    )
    _emit_step(
        "ws_read",
        "done",
        "Grounded answer ready",
        f"Verified against {ws.brand_profile.brand_name} saved books",
    )
    reply_content = reply.content
    empty_real_workspace = False
    if reply_content.startswith(EMPTY_BOOKS_REPLY_START) and not ws.seeded:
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
        safe_end_state=reply.safe_end_state or ws.safe_end_state,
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
        except SavedDataUnreadableError as exc:
            event_queue.put({"type": "error", "error": str(exc)})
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
