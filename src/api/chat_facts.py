"""Collect the facts of one named month for Ask Lemon, and choose which month that is.

Every figure comes from the code that puts it on a screen: the GST return of Monthly Filing,
the saved month of Money & Tax, the To-Do page and the TDS register.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from src.ai.answer_parts import claimable_credit, month_label, period_label
from src.ai.books_answers import bill_facts
from src.ai.question_topics import (
    BILL_TOPICS,
    DAY_TOPICS,
    asked_return_period,
    drop_this_month,
    due_forms,
    due_period,
    is_deadline_question,
    months_asked,
    period_months,
    question_topics,
    says_this_month,
    single_day_period,
)
from src.db.filing_repo import _line_is_return
from src.db.store import WorkspaceStore
from src.engine.deadline_nudges import self_paid_gst
from src.engine.founder_inbox import build_founder_inbox
from src.export.month_books import ordered_total, sales_after_returns
from src.schema import (
    ChatBill,
    ChatCreditFigures,
    ChatDueDate,
    ChatHeldCredit,
    ChatMarketplaceFigures,
    ChatMonthAmount,
    ChatMonthFacts,
    ChatMonthSummary,
    ChatRefund,
    ChatReturnFigures,
    ChatSalesFigures,
    ChatTdsLine,
    ChatTodo,
    CreditNote,
    FounderInboxCategory,
    FounderInboxResponse,
    GSTR2BReconResult,
    MarketplacePayout,
    SafeEndState,
    StoredPurchaseBill,
    UnifiedFilingPrepareRequest,
    WorkspaceStateResponse,
    default_return_period,
)

ZERO = Decimal("0.00")
_PAISE = Decimal("0.01")
# The day of the next month a monthly date falls on.
_DUE_DAY = {"gstr1": 11, "gstr2b": 14, "gstr3b": 20, "tds": 7}
# The TDS return of a quarter: (years later, month, day), by the quarter's last month.
_TDS_RETURN_DUE = {6: (0, 7, 31), 9: (0, 10, 31), 12: (1, 1, 31), 3: (0, 5, 31)}


def due_date(form: str, period: str) -> date:
    """When a form of one month falls due, by the same day rules as the filing calendar."""
    month, year = int(period[:2]), int(period[2:])
    if form == "tds_return":
        later, due_month, day = _TDS_RETURN_DUE[((month - 1) // 3 + 1) * 3]
        return date(year + later, due_month, day)
    if form == "tds" and month == 3:
        return date(year, 4, 30)
    following = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return following.replace(day=_DUE_DAY[form])


def _next_due_period(form: str, today: date) -> str:
    """The oldest recent month whose date has not passed yet."""
    months = [today.replace(day=1)]
    for _ in range(5):
        months.insert(0, (months[0] - timedelta(days=1)).replace(day=1))
    for month in months:
        period = default_return_period(month)
        if due_date(form, period) >= today:
            return period
    return default_return_period(today)


def due_dates_for(question: str, today: date) -> tuple[ChatDueDate, ...]:
    """The dates a due-date question asks for: of the month it names, else the next ones."""
    named = due_period(question, today=today)
    rows = []
    for form in due_forms(question):
        if form == "other":
            continue
        period = named or _next_due_period(form, today)
        rows.append(ChatDueDate(form=form, period=period, due=due_date(form, period)))
    return tuple(rows)


def month_to_file(today: date) -> str:
    """Up to and including the 20th, the month before; then this month (getFilingPeriod)."""
    day = today if today.day > 20 else today.replace(day=1) - timedelta(days=1)
    return default_return_period(day)


def _month_order(period: str) -> tuple[str, str]:
    return period[2:], period[:2]


def choose_month(
    question: str,
    *,
    today: date,
    saved: set[str],
    saved_word: str = "No sales are",
    gst_to_pay: bool = False,
    day_month: str = "",
) -> tuple[str, str, str]:
    """(period to answer for, the month the founder pointed to, note when they differ).

    A month named in the question is never replaced. ``saved`` holds the months that have
    something for this kind of question. ``day_month`` is the month of a day or week asked.
    """
    current = default_return_period(today)
    this_month = says_this_month(question) or day_month == current
    named = asked_return_period(drop_this_month(question), today=today, default="")
    if day_month:
        named = "" if day_month == current else day_month
    if named:
        return named, named, ""
    previous = default_return_period(today.replace(day=1) - timedelta(days=1))
    if this_month:
        if current in saved or previous not in saved:
            return current, current, ""
        wanted, period, asked = current, previous, previous
    else:
        wanted, asked = month_to_file(today), ""
        if wanted in saved or not saved:
            return wanted, asked, ""
        period = max(saved, key=_month_order)
    start = f"{saved_word} saved for {month_label(wanted)} yet."
    if gst_to_pay and wanted == current and period == previous:
        month_name = month_label(current).split(" ")[0]
        return period, asked, (
            f"{start} The GST you pay in {month_name} is for {month_label(previous)}."
        )
    return period, asked, f"{start} These numbers are for {month_label(period)}."


def founder_inbox_for(
    store: WorkspaceStore,
    *,
    company_id: str | None = None,
    return_period: str | None = None,
    selected_month: str | None = None,
) -> FounderInboxResponse:
    """The To-Do page. Raises ValueError for a month that cannot be read."""
    ws = store.get_workspace_state(company_id=company_id, return_period=return_period)
    months = store.list_sales_months(
        company_id=ws.active_company_id,
        selected=ws.active_return_period or selected_month or "",
    )
    gstr2b_months = store.list_gstr2b_months(company_id=ws.active_company_id)
    if ws.active_return_period:
        months = [month for month in months if month.return_period == ws.active_return_period]
        gstr2b_months = [
            month
            for month in gstr2b_months
            if month.return_period == ws.active_return_period
        ]
    nudge_logs = store.list_vendor_nudge_logs(
        company_id=ws.active_company_id,
        return_period=ws.active_return_period or "",
    )
    return build_founder_inbox(
        ws,
        sales_months=months,
        gstr2b_months=gstr2b_months,
        nudge_logs=nudge_logs,
    )


def month_page_state(
    store: WorkspaceStore, *, company_id: str | None, return_period: str
) -> WorkspaceStateResponse:
    """The workspace of one month, with its sales after the returns of that month."""
    ws = store.get_workspace_state(company_id=company_id, return_period=return_period)
    snapshot = ws.latest_sales_recon
    if snapshot is None:
        return ws
    period, owner = snapshot.return_period, snapshot.company_id
    run = store.get_latest_sales_summary(return_period=period, company_id=owner)
    if run is None:
        return ws
    notes, _questions = store.list_credit_notes_for_month(period, company_id=owner)
    total = sales_after_returns(run[0], notes)
    return ws.model_copy(
        update={
            "latest_sales_recon": snapshot.model_copy(update={"sales_after_returns_total": total})
        }
    )


def _channel_name(channel: str) -> str:
    return {"amazon_in": "Amazon", "flipkart": "Flipkart"}.get(channel, channel.title())


def _marketplaces(
    store: WorkspaceStore, company_id: str, period: str
) -> tuple[tuple[ChatMarketplaceFigures, ...], list[ChatRefund]]:
    """The newest saved file of each marketplace for the month, and its returns."""
    figures: list[ChatMarketplaceFigures] = []
    returns: list[ChatRefund] = []
    seen: set[str] = set()
    runs = store.list_marketplace_sales_runs(
        company_id=company_id, return_period=period, limit=200
    )
    for run in runs:
        if run.channel in seen:
            continue
        seen.add(run.channel)
        name = _channel_name(run.channel)
        total = ZERO
        for line in run.outward_lines:
            value = line.taxable_value + line.cgst + line.sgst + line.igst + line.cess
            if _line_is_return(line):
                total -= value
                returns.append(
                    ChatRefund(order_id=line.doc_no, amount=value, marketplace=name)
                )
            else:
                total += value
        payouts = run.summary.get("payouts")
        figures.append(
            ChatMarketplaceFigures(
                channel=run.channel,
                name=name,
                sales_incl_gst=total,
                invoices_total=int(run.summary.get("invoices_total") or 0),
                invoices_included=int(run.summary.get("invoices_included") or 0),
                payout=(
                    sum(
                        (MarketplacePayout.model_validate(item).amount for item in payouts),
                        ZERO,
                    )
                    if payouts
                    else None
                ),
            )
        )
    return tuple(sorted(figures, key=lambda item: item.name)), returns


# Why the GSTR-2B check does not count the credit of a bill, by the check's own finding.
_HELD_REASONS = {
    "BOOK_BILL_HARD_BLOCKED": "error",
    "SEC_16_4_ITC_TIME_BAR_EXPIRED": "too_late",
    "RCM_BILL_PENDING_APPROVAL": "waiting",
    "UNAPPROVED_BOOK_BILL_HELD": "waiting",
    "ITC_MISSING_IN_GSTR2B": "not_reported",
    "GSTR2B_DOMESTIC_RCM_DETECTED": "reverse_charge",
    "GSTR2B_TAX_HEAD_MISMATCH": "tax_kind_differs",
    "GSTR2B_VALUE_MISMATCH": "amounts_differ",
}


def _held_items(
    recon: GSTR2BReconResult, bill_keys: dict[str, tuple[str, str]]
) -> list[tuple[tuple[str, str], date | None, ChatHeldCredit]]:
    # A finding names its bill by bill id, or by invoice number.
    reasons: dict[tuple[str, str], str] = {}
    by_number: dict[str, str] = {}
    for finding in recon.exceptions:
        reason = _HELD_REASONS.get(finding.code)
        ref = str(finding.metadata.get("ref", ""))
        if not reason or not ref:
            continue
        if ref in bill_keys:
            reasons[bill_keys[ref]] = reason
        # The check names a supplier abroad differently from the bill, so the number counts too.
        number = bill_keys[ref][1] if ref in bill_keys else ref.strip().upper()
        by_number[number] = reason
    numbers = [item.invoice_no.strip().upper() for item in recon.items if item.at_risk_itc > ZERO]
    held = []
    for item in recon.items:
        if item.at_risk_itc <= ZERO:
            continue
        key = (item.supplier_gstin.strip().upper(), item.invoice_no.strip().upper())
        fallback = "not_reported" if item.status.value == "missing_in_2b" else "other"
        # Two suppliers can use one invoice number: then the number names neither.
        if numbers.count(key[1]) == 1:
            fallback = by_number.get(key[1], fallback)
        held.append(
            (
                key,
                item.invoice_date,
                ChatHeldCredit(
                    supplier_name=item.supplier_name,
                    invoice_no=item.invoice_no,
                    amount=item.at_risk_itc,
                    reason=reasons.get(key, fallback),
                ),
            )
        )
    return held


def _bill_keys(ws: WorkspaceStateResponse) -> dict[str, tuple[str, str]]:
    return {
        bill.bill_id: (
            bill.result.vendor_gstin.strip().upper(),
            (bill.result.invoice_no or bill.bill_id).strip().upper(),
        )
        for bill in (*ws.pending_bills, *ws.verified_bills)
    }


def _held_without_reminder(
    store: WorkspaceStore,
    company_id: str,
    periods: list[str],
    bill_keys: dict[str, tuple[str, str]],
) -> tuple[ChatHeldCredit, ...]:
    """Credit at risk that no supplier reminder stands for, in every saved check."""
    found: list[ChatHeldCredit] = []
    for index, period in enumerate(periods):
        run = store.get_latest_gstr2b_run(return_period=period, company_id=company_id)
        if run is None:
            continue
        recon = run[0]
        reminded = {
            (nudge.vendor_gstin.strip().upper(), nudge.invoice_no.strip().upper())
            for nudge in recon.whatsapp_nudges
        }
        for key, invoice_date, item in _held_items(recon, bill_keys):
            # A bill without a date is in every month's check; it counts in the newest one.
            if key not in reminded and (index == 0 or invoice_date is not None):
                found.append(item)
    return tuple(found)


def _paise(amount: Decimal) -> Decimal:
    return amount.quantize(_PAISE, rounding=ROUND_HALF_UP)


def _return_figures(
    ctx: dict[str, Any], waiting: Iterable[StoredPurchaseBill] = ()
) -> ChatReturnFigures:
    util = ctx["prep"].gstr3b_utilization
    return ChatReturnFigures(
        state=ctx["final_state"],
        has_sales=bool(ctx.get("has_sales_data")) and not ctx.get("no_sales_uploaded"),
        orders_total=int(ctx.get("orders_total_count") or 0),
        orders_included=int(ctx.get("orders_included_count") or 0),
        left_out_reasons=tuple(ctx.get("orders_excluded_reasons") or ()),
        open_points=tuple(ctx.get("open_points") or ()),
        money_notes=tuple(ctx.get("money_notes") or ()),
        gst_on_sales=_paise(util.output_igst + util.output_cgst + util.output_sgst),
        credit_used=_paise(
            util.itc_used_on_igst + util.itc_used_on_cgst + util.itc_used_on_sgst
        ),
        self_paid_gst=_paise(util.cash_payable_rcm_igst),
        gst_to_pay=_paise(util.total_cash_payable),
        self_paid_waiting=self_paid_gst(waiting),
        cash_igst=_paise(util.cash_payable_igst + util.rcm_igst_cash_mandatory),
        cash_cgst=_paise(util.cash_payable_cgst),
        cash_sgst=_paise(util.cash_payable_sgst),
    )


def _credit_figures(
    check: Any, held: tuple[ChatHeldCredit, ...] = ()
) -> ChatCreditFigures:
    """From a GSTR-2B check: the one the return replays, or the saved one."""
    return ChatCreditFigures(
        claimable_from_suppliers=check.safe_claimable_itc_table_4a5,
        claimable_self_paid_imports=check.rcm_itc_table_4a2,
        claimable_self_paid_india=check.rcm_itc_table_4a3,
        held_total=check.at_risk_itc_missing_or_mismatch,
        held=held,
        not_allowed=check.ineligible_itc_table_4d1,
        not_in_books=check.unbooked_only_in_2b_itc,
    )


def _todo_item(item: Any) -> ChatTodo:
    payload = item.action_payload
    orders = payload.get("order_ids") or [payload.get("order_id") or ""]
    bill_id = ""
    if item.category == FounderInboxCategory.APPROVAL:
        bill_id = str(payload.get("bill_id") or item.id.removeprefix("bill-"))
    return ChatTodo(
        title=item.title,
        bill_id=bill_id,
        amount_label=item.rupee_impact_label,
        reason=item.plain_reason,
        amount=item.rupee_impact,
        code=str(payload.get("code") or ""),
        order_ids=tuple(str(order) for order in orders if order),
        count=int(payload.get("count") or 0),
    )


def _due_dates(inbox: FounderInboxResponse) -> list[tuple[date, str]]:
    return sorted(
        (date.fromisoformat(str(item.action_payload["due_date"])), item.title)
        for item in inbox.items
        if item.category == FounderInboxCategory.DEADLINE
        and item.action_payload.get("due_date")
    )


def _saved_months(
    store: WorkspaceStore,
    company_id: str,
    sales_periods: set[str],
    bills: tuple[ChatBill, ...],
    credit_periods: set[str],
    credit_notes: dict[str, list[CreditNote]],
) -> tuple[ChatMonthSummary, ...]:
    bill_periods = {bill.return_period for bill in bills if bill.return_period}
    months: list[ChatMonthSummary] = []
    for period in sorted(
        sales_periods | bill_periods | credit_periods, key=_month_order, reverse=True
    ):
        shopify = None
        markets: tuple[ChatMarketplaceFigures, ...] = ()
        if period in sales_periods:
            run = store.get_latest_sales_summary(return_period=period, company_id=company_id)
            if run is not None:
                shopify = sales_after_returns(run[0], credit_notes.get(period, []))
            markets = _marketplaces(store, company_id, period)[0]
        months.append(
            ChatMonthSummary(
                period=period,
                shopify_sales=shopify,
                marketplace_sales=(
                    sum((m.sales_incl_gst for m in markets), ZERO) if markets else None
                ),
                marketplaces=tuple(m.name for m in markets),
                has_bills=period in bill_periods,
                has_credit_file=period in credit_periods,
            )
        )
    return tuple(months)


def _order_refunds(
    store: WorkspaceStore,
    company_id: str,
    sales_periods: set[str],
    today: date,
    credit_notes: dict[str, list[CreditNote]],
) -> tuple[ChatRefund, ...]:
    """Every refund from the first saved sales month to this month."""
    if not sales_periods:
        return ()
    year, month = min((int(p[2:]), int(p[:2])) for p in sales_periods)
    rows: list[ChatRefund] = []
    while (year, month) <= (today.year, today.month):
        period = f"{month:02d}{year:04d}"
        rows += [
            ChatRefund(order_id=note.original_order_id, amount=note.total_value, period=period)
            for note in credit_notes.get(period, [])
        ]
        if period in sales_periods:
            rows += [
                refund.model_copy(update={"period": period})
                for refund in _marketplaces(store, company_id, period)[1]
            ]
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return tuple(rows)


def _with_month_figures(
    store: WorkspaceStore,
    company_id: str,
    months: tuple[ChatMonthSummary, ...],
    question: str,
    today: date,
) -> tuple[ChatMonthSummary, ...]:
    """Add the GST and the credit of each month a month by month question asks about."""
    kind, values = months_asked(question, today=today)
    filled: dict[str, ChatMonthSummary] = {month.period: month for month in months}
    if kind == "period":
        sold = sorted(
            (
                period
                for period, month in filled.items()
                if month.shopify_sales is not None or month.marketplace_sales is not None
            ),
            key=lambda period: (period[2:], period[:2]),
            reverse=True,
        )
        # Nothing saved in the period asked: the newest saved months are shown instead.
        if not set(sold) & set(values):
            values = (*values, *sold[:3])
    for period, month in list(filled.items()):
        if (kind in ("months", "period") and period not in values) or (
            kind == "year" and not period.endswith(values[0])
        ):
            continue
        try:
            ctx = _compile_context(store, period)
        except ValueError:
            continue
        figures = _return_figures(ctx)
        update: dict[str, Decimal] = {}
        if figures.has_sales:
            update = {"gst_on_sales": figures.gst_on_sales, "gst_to_pay": figures.gst_to_pay}
        check = ctx.get("replayed_gstr2b_recon")
        if check is not None:
            update["credit"] = claimable_credit(_credit_figures(check))
        filled[period] = month.model_copy(update=update)
    return tuple(filled.values())


def _compile_context(store: WorkspaceStore, period: str) -> dict[str, Any]:
    # Imported here: the routers package imports the founder router, which imports this module.
    from src.api.routers.filing import _compile_period_filing_context

    return _compile_period_filing_context(store, period, UnifiedFilingPrepareRequest())


def collect_chat_facts(
    store: WorkspaceStore,
    question: str,
    *,
    today: date,
    routed_intent: str | None = None,
    gst_to_pay: bool = False,
    period: str = "",
) -> ChatMonthFacts:
    """The facts of the month the question is about.

    With ``period`` the facts are of that month, whatever the question says.
    """
    ws = store.get_workspace_state()
    company_id = ws.active_company_id
    sales_periods = {
        month.return_period for month in store.list_sales_months(company_id=company_id)
    }
    # Listing the checks also runs old ones again, so it comes before reading any of them.
    check_months = store.list_gstr2b_months(company_id=company_id)
    credit_periods = {month.return_period for month in check_months}
    tds_lines = store.tds.list_all_tds(company_id=company_id)
    tds_periods = {entry.return_period for entry in tds_lines if entry.total_tds_payable_inr > ZERO}
    bills = bill_facts(ws)
    topics = question_topics(
        question, routed_intent, tuple(bill.vendor_name for bill in bills), today=today
    )

    saved = set(sales_periods)
    saved_word = "No sales are"
    if not gst_to_pay:
        if BILL_TOPICS & set(topics):
            saved |= {bill.return_period for bill in bills if bill.return_period}
        if (BILL_TOPICS - {"credit"}) & set(topics):
            saved_word = "Nothing is"
        if "credit" in topics:
            saved |= credit_periods
        if "tds" in topics:
            # "TDS this month" is about this month unless TDS is saved for the one before.
            saved = tds_periods if says_this_month(question) else saved | tds_periods
            saved_word = "Nothing is"
    day_month = ""
    empty_range = ""
    if not gst_to_pay and DAY_TOPICS & set(topics):
        day_month = single_day_period(question, today=today)
    if not period and not gst_to_pay and not day_month:
        # A range asked of one thing: the newest month in it that has something.
        asked = period_months(question, today=today)
        if asked and months_asked(question, today=today)[0] != "period":
            inside = [value for value in asked if value in saved]
            period = max(inside, key=lambda value: (value[2:], value[:2]), default="")
            empty_range = "" if inside else period_label(asked)
    named, note = period, ""
    if not period:
        period, named, note = choose_month(
            question,
            today=today,
            saved=saved,
            saved_word=saved_word,
            gst_to_pay=gst_to_pay,
            day_month=day_month,
        )
        if empty_range:
            note = (
                f"{saved_word} saved for {empty_range}. These numbers are for "
                f"{month_label(period)}."
            )

    month_ws = store.get_workspace_state(company_id=company_id, return_period=period)
    credit_notes = store.list_credit_notes_by_month(company_id=company_id)
    notes = credit_notes.get(period, [])
    returned = sum((note_.total_value for note_ in notes), ZERO)
    sales = None
    snapshot = month_ws.latest_sales_recon
    if snapshot is not None:
        run = store.get_latest_sales_summary(return_period=period, company_id=company_id)
        sales = ChatSalesFigures(
            sales_after_returns=(
                sales_after_returns(run[0], notes)
                if run is not None
                else snapshot.net_gst_sales_total
            ),
            refunds_total=returned,
            ordered_total=ordered_total(run[0]) if run is not None else None,
            orders=run[0].total_orders if run is not None else None,
            bank_received=snapshot.bank_received_total,
            razorpay_net=run[0].prepaid_settled_net_total if run is not None else None,
            cod_pending=snapshot.cod_pending_total,
            weight_dispute=snapshot.weight_discrepancy_total,
            gateway_fees=run[0].gateway_fees_total if run is not None else ZERO,
            gateway_gst=run[0].gateway_gst_itc_total if run is not None else ZERO,
        )

    figures = None
    credit = None
    unreadable = False
    return_error = ""
    bill_keys = _bill_keys(ws)
    try:
        ctx = _compile_context(store, period)
    except ValueError as exc:
        return_error = str(exc).strip() or "some saved data is missing."
        if month_ws.latest_gstr2b_recon is not None:
            credit = _credit_figures(month_ws.latest_gstr2b_recon)
    else:
        figures = _return_figures(ctx, month_ws.pending_bills)
        replayed = ctx.get("replayed_gstr2b_recon")
        unreadable = bool(ctx.get("gstr2b_replay_failed"))
        if replayed is not None:
            held = tuple(item for _key, _date, item in _held_items(replayed, bill_keys))
            credit = _credit_figures(replayed, held)

    markets, market_returns = _marketplaces(store, company_id, period)
    refunds = [
        ChatRefund(
            order_id=note_.original_order_id,
            amount=note_.total_value,
            date_is_estimated=note_.date_is_estimated,
        )
        for note_ in notes
    ] + market_returns

    inbox = founder_inbox_for(store)
    due = _due_dates(inbox)
    cod = [
        ChatMonthAmount(period=month.return_period, amount=month.cod_pending_total)
        for month in store.list_sales_months(company_id=company_id)
        if month.cod_pending_total > ZERO
    ]

    state = SafeEndState.NEEDS_REVIEW
    if return_error or not ws.books_balanced:
        state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif figures is not None and figures.has_sales:
        state = figures.state

    months = _saved_months(
        store, company_id, sales_periods, bills, credit_periods, credit_notes
    )
    if "by_month" in topics:
        months = _with_month_figures(store, company_id, months, question, today)

    return ChatMonthFacts(
        brand_name=ws.brand_profile.brand_name,
        today=today,
        period=period,
        month_note=note,
        named_period=named,
        state=state,
        return_figures=figures,
        return_error=return_error,
        sales=sales,
        marketplaces=markets,
        refunds=tuple(refunds),
        order_refunds=(
            _order_refunds(store, company_id, sales_periods, today, credit_notes)
            if "order" in topics
            else ()
        ),
        credit=credit,
        credit_file_unreadable=unreadable,
        held_other=_held_without_reminder(
            store, company_id, [month.return_period for month in check_months], bill_keys
        ),
        tds=tuple(
            ChatTdsLine(
                vendor_name=entry.vendor_name,
                amount=entry.total_tds_payable_inr,
                due_date=entry.tds_deposit_due_date,
            )
            for entry in tds_lines
            if entry.return_period == period and entry.total_tds_payable_inr > ZERO
        ),
        bills=bills,
        todo=tuple(
            _todo_item(item)
            for item in inbox.items
            if item.category != FounderInboxCategory.DEADLINE
            and not item.action_payload.get("is_optional")
        ),
        next_due_title=due[0][1] if due else "",
        next_due_date=due[0][0] if due else None,
        cod_by_month=tuple(sorted(cod, key=lambda row: _month_order(row.period), reverse=True)),
        months=months,
        tds_months=tuple(sorted(tds_periods, key=_month_order)),
        due_dates=due_dates_for(question, today) if is_deadline_question(question) else (),
    )
