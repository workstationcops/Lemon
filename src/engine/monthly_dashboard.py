"""Deterministic 5-step Monthly Close progress and multi-month cash metrics engine.

Zero AI/HTTP imports and exact Decimal money math only.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from src.db.migrations import normalize_return_period
from src.db.store import WorkspaceStore
from src.engine.bank_month import read_month_bank_status
from src.engine.deadline_nudges import gst_due_date, self_paid_gst
from src.engine.gst import _q, format_inr
from src.engine.inbox_sales import MONTH_NAMES, month_label
from src.engine.purchase_bills import is_clean_bill_for_bulk_approval
from src.engine.vendor_reminders import build_batch_vendor_reminders
from src.schemas import (
    SafeEndState,
    UnifiedFilingPrepareRequest,
    WorkspaceGSTR2BSnapshot,
    WorkspaceSalesMonth,
    WorkspaceStateResponse,
    default_return_period,
    default_today_ist,
)
from src.schemas.dashboard import (
    MonthlyCashMetricPoint,
    MonthlyCloseBarState,
    MonthlyCloseStep,
    MonthlyDashboardResponse,
)

ZERO = Decimal("0.00")


_StepStatus = Literal["done", "warning", "error", "pending"]


def _period_sort_key_asc(period: str) -> tuple[int, int]:
    if len(period) == 6 and period.isdigit():
        return int(period[2:]), int(period[:2])
    return (0, 0)


def _short_month_label(period: str) -> str:
    if len(period) == 6 and period.isdigit():
        m = int(period[:2])
        if 1 <= m <= 12:
            return f"{MONTH_NAMES[m - 1]} '{period[4:]}"
    return period


def _count(number: int, one: str, many: str) -> str:
    return f"{number} {one if number == 1 else many}"


# The credit in these is left out of the return, so the return itself is right. Step 4 deals with
# the suppliers, and the CA pack lists every one of them.
_LEFT_OUT_CREDIT_CODES = frozenset(
    {
        "ITC_MISSING_IN_GSTR2B",
        "GSTR2B_VALUE_MISMATCH",
        "GSTR2B_TAX_HEAD_MISMATCH",
        "INVOICE_ONLY_IN_GSTR2B",
    }
)


def _return_is_ready(ctx: dict[str, Any]) -> bool:
    if not (ctx.get("gstr1_valid") and ctx.get("gstr3b_valid")):
        return False
    if ctx.get("final_state") == SafeEndState.AUTO_VERIFIED:
        return True
    prep = ctx.get("prep")
    open_points = [*(ctx.get("compile_exceptions") or ()), *(prep.exceptions if prep else ())]
    return (
        ctx.get("final_state") == SafeEndState.NEEDS_REVIEW
        and bool(open_points)
        and all(point.code in _LEFT_OUT_CREDIT_CODES for point in open_points)
    )


def _build_close_bar(
    *,
    store: WorkspaceStore,
    company_id: str,
    return_period: str,
    month_ws: WorkspaceStateResponse,
    sales_month: WorkspaceSalesMonth | None,
    gstr2b_snap: WorkspaceGSTR2BSnapshot | None,
    compiled_ctx: dict[str, Any] | None,
) -> MonthlyCloseBarState:
    period = return_period
    label = month_label(period)
    profile = month_ws.brand_profile
    compiled_ok = compiled_ctx is not None and month_ws.books_balanced and _return_is_ready(
        compiled_ctx
    )

    # 1. Bills
    pending_bills = month_ws.pending_bills
    verified_bills = month_ws.verified_bills
    total_bills = len(pending_bills) + len(verified_bills)
    hard_blocked_bills = sum(
        1 for b in pending_bills if b.result.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK
    )
    clean_pending = sum(
        1
        for b in pending_bills
        if is_clean_bill_for_bulk_approval(
            b.draft,
            b.result,
            brand_state=profile.brand_state,
            brand_gstin=profile.brand_gstin,
        )[0]
    )
    if total_bills == 0 and compiled_ok:
        bills_step = MonthlyCloseStep(
            step_index=0,
            step_number=1,
            key="bills",
            label="Bills",
            status="done",
            detail="No bills this month",
            action_target="money_bills",
            count_pending=0,
        )
    elif total_bills == 0:
        bills_step = MonthlyCloseStep(
            step_index=0,
            step_number=1,
            key="bills",
            label="Bills",
            status="pending",
            detail="Add bills for this month",
            action_target="money_bills",
            count_pending=0,
        )
    elif len(pending_bills) > 0:
        bills_step = MonthlyCloseStep(
            step_index=0,
            step_number=1,
            key="bills",
            label="Bills",
            status="error" if hard_blocked_bills > 0 else "warning",
            detail=(
                f"{clean_pending} ready to approve"
                if clean_pending == len(pending_bills)
                else f"{len(pending_bills)} to review"
            ),
            action_target="todo",
            count_pending=len(pending_bills),
        )
    else:
        bills_step = MonthlyCloseStep(
            step_index=0,
            step_number=1,
            key="bills",
            label="Bills",
            status="done",
            detail=f"{len(verified_bills)} clean",
            action_target="money_bills",
            count_pending=0,
        )

    # 2. Sales
    sales_snap = month_ws.latest_sales_recon
    mkt_channels = sales_month.marketplace_channels if sales_month is not None else ()
    mkt_problems = sales_month.marketplace_problems if sales_month is not None else ()
    has_any_sales = sales_snap is not None or len(mkt_channels) > 0
    if not has_any_sales:
        sales_step = MonthlyCloseStep(
            step_index=1,
            step_number=2,
            key="sales",
            label="Sales",
            status="pending",
            detail="Upload your sales file",
            action_target="setup_marketplaces",
            count_pending=1,
        )
    else:
        sales_issues = (
            len(sales_snap.exceptions) if sales_snap is not None else 0
        ) + len(mkt_problems)
        if sales_issues > 0 or (
            sales_snap is not None and sales_snap.safe_end_state != SafeEndState.AUTO_VERIFIED
        ):
            sales_step = MonthlyCloseStep(
                step_index=1,
                step_number=2,
                key="sales",
                label="Sales",
                status="warning",
                detail=_count(max(1, sales_issues), "item to check", "items to check"),
                action_target="todo",
                count_pending=max(1, sales_issues),
            )
        else:
            net_sales = (
                sales_snap.sales_after_returns_total
                if sales_snap is not None and sales_snap.sales_after_returns_total is not None
                else (sales_snap.net_gst_sales_total if sales_snap is not None else ZERO)
            )
            sales_step = MonthlyCloseStep(
                step_index=1,
                step_number=2,
                key="sales",
                label="Sales",
                status="done",
                detail=format_inr(net_sales) if net_sales > ZERO else "Sales checked",
                action_target="filing_step3",
                count_pending=0,
            )

    # 3. Bank. Lines with nothing to match, such as salary or rent, go to the CA in the pack.
    bank = read_month_bank_status(
        store.list_bank_recon_runs(company_id=company_id, return_period=period, limit=20)
    )
    bank_status: _StepStatus = "warning"
    bank_open = 0
    if not bank.has_statement:
        bank_status, bank_open = "pending", 1
        bank_detail = "Upload bank statement"
    elif not bank.totals_agree:
        bank_status, bank_open = "error", 1
        bank_detail = "Balances do not add up"
    elif bank.wrong_amount_count:
        bank_open = bank.wrong_amount_count
        bank_detail = _count(bank_open, "amount to check", "amounts to check")
    elif bank.missing_payout_count:
        bank_open = bank.missing_payout_count
        bank_detail = _count(bank_open, "payout not in the bank", "payouts not in the bank")
    else:
        bank_status = "done"
        bank_detail = f"{bank.lines_matched} of {bank.lines_read} matched"
        if bank.lines_to_sort:
            bank_detail += f", {len(bank.lines_to_sort)} for your CA"
    bank_step = MonthlyCloseStep(
        step_index=2,
        step_number=3,
        key="bank",
        label="Bank",
        status=bank_status,
        detail=bank_detail,
        action_target="setup_banking",
        count_pending=bank_open,
    )

    # 4. Supplier credit (GSTR-2B). Credit a supplier has not filed yet stays out of the return,
    # so the month can close once every such supplier was reminded.
    portal_status: _StepStatus = "warning"
    portal_open = 0
    if gstr2b_snap is None:
        portal_status, portal_open = "pending", 1
        portal_detail = "Upload GSTR-2B file"
    elif gstr2b_snap.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
        portal_status, portal_open = "error", 1
        portal_detail = "Check the GSTR-2B file"
    else:
        reminders = build_batch_vendor_reminders(
            [gstr2b_snap], store.list_vendor_nudge_logs(company_id=company_id, limit=2000)
        )
        to_remind = reminders.not_nudged_count + reminders.followup_due_count
        if gstr2b_snap.near_match_suggestions:
            portal_open = len(gstr2b_snap.near_match_suggestions)
            portal_detail = _count(
                portal_open, "possible invoice typo", "possible invoice typos"
            )
        elif gstr2b_snap.date_questions:
            portal_open = len(gstr2b_snap.date_questions)
            portal_detail = _count(portal_open, "bill date to check", "bill dates to check")
        elif gstr2b_snap.late_bills:
            portal_open = len(gstr2b_snap.late_bills)
            portal_detail = _count(portal_open, "older bill to confirm", "older bills to confirm")
        elif to_remind:
            portal_open = to_remind
            portal_detail = _count(to_remind, "supplier to remind", "suppliers to remind")
        else:
            portal_status = "done"
            if reminders.total_suppliers:
                portal_detail = (
                    f"{format_inr(reminders.total_stuck_itc_inr)} waits for "
                    + _count(reminders.total_suppliers, "supplier", "suppliers")
                )
            elif gstr2b_snap.unbooked_only_in_2b_itc > ZERO:
                portal_detail = (
                    f"Matched. {format_inr(gstr2b_snap.unbooked_only_in_2b_itc)} is for bills "
                    "you have not added"
                )
            else:
                portal_detail = "All matched with GSTR-2B"
    portal_step = MonthlyCloseStep(
        step_index=3,
        step_number=4,
        key="portal_match",
        label="Supplier credit",
        status=portal_status,
        detail=portal_detail,
        action_target="filing_step2",
        count_pending=portal_open,
    )

    # 5. Ready for CA
    steps_before_ready = (bills_step, sales_step, bank_step, portal_step)
    prior_done = sum(1 for s in steps_before_ready if s.status == "done")
    if compiled_ok and prior_done == 4:
        ca_step = MonthlyCloseStep(
            step_index=4,
            step_number=5,
            key="ready_for_ca",
            label="Ready for CA",
            status="done",
            detail="Clean & ready to export",
            action_target="setup_ca",
            count_pending=0,
        )
    elif compiled_ok and len(pending_bills) == 0:
        missing_labels = [s.label for s in steps_before_ready if s.status != "done"]
        ca_step = MonthlyCloseStep(
            step_index=4,
            step_number=5,
            key="ready_for_ca",
            label="Ready for CA",
            status="warning" if missing_labels else "done",
            detail=f"Finish {', '.join(missing_labels)}" if missing_labels else "Ready for CA",
            action_target="filing_step3",
            count_pending=len(missing_labels),
        )
    else:
        ca_step = MonthlyCloseStep(
            step_index=4,
            step_number=5,
            key="ready_for_ca",
            label="Ready for CA",
            status="pending",
            detail="Complete checks 1–4 first",
            action_target="filing_step3",
            count_pending=4 - prior_done,
        )

    all_steps = (bills_step, sales_step, bank_step, portal_step, ca_step)
    done_count = sum(1 for s in all_steps if s.status == "done")
    first_open = next((s.step_index for s in all_steps if s.status != "done"), 4)
    pct = (done_count * 100) // 5
    if done_count == 5:
        summary_text = "This month is closed and ready for your CA."
    else:
        next_step = all_steps[first_open]
        summary_text = f"{done_count} of 5 steps done. Next: {next_step.label} ({next_step.detail})."

    return MonthlyCloseBarState(
        return_period=period,
        period_label=label,
        active_step_index=first_open,
        completed_steps=done_count,
        total_steps=5,
        percent_complete=pct,
        ready_for_ca=(ca_step.status == "done"),
        summary_text=summary_text,
        steps=all_steps,
    )


def _cash_point_for_period(
    *,
    store: WorkspaceStore,
    company_id: str,
    period: str,
    month_ws: WorkspaceStateResponse,
    gstr2b_snap: WorkspaceGSTR2BSnapshot | None,
    compiled_ctx: dict[str, Any] | None,
) -> MonthlyCashMetricPoint:
    sales_snap = month_ws.latest_sales_recon
    bank_runs = store.list_bank_recon_runs(company_id=company_id, return_period=period, limit=1)
    latest_bank = bank_runs[0] if bank_runs else None
    mkt_runs = store.list_marketplace_sales_runs(
        company_id=company_id, return_period=period, limit=20
    )

    cash_received = _q(sales_snap.bank_received_total) if sales_snap is not None else ZERO
    seen_mkt_channels: set[str] = set()
    for mrun in mkt_runs:
        if mrun.channel in seen_mkt_channels:
            continue
        seen_mkt_channels.add(mrun.channel)
        raw_payout = mrun.summary.get("total_net_payout_received_inr")
        if raw_payout is not None:
            try:
                cash_received = _q(cash_received + Decimal(str(raw_payout)))
            except (InvalidOperation, ValueError):
                raw_payout = None
    if cash_received == ZERO and latest_bank is not None and latest_bank.result is not None:
        cash_received = _q(latest_bank.result.matched_inflows_inr or latest_bank.result.total_credits_inr)

    stuck_cod = _q(sales_snap.cod_pending_total) if sales_snap is not None else ZERO

    cash_gst_due = ZERO
    credit_left = ZERO
    if compiled_ctx is not None:
        prep = compiled_ctx.get("prep")
        if prep is not None:
            util = prep.gstr3b_utilization
            cash_gst_due = _q(util.total_cash_payable)
            credit_left = _q(
                util.closing_itc_igst + util.closing_itc_cgst + util.closing_itc_sgst
            )
    if compiled_ctx is None and gstr2b_snap is not None:
        opening = store.get_opening_credit_ledger(period, company_id=company_id)
        credit_left = _q(
            opening.opening_itc_igst
            + opening.opening_itc_cgst
            + opening.opening_itc_sgst
            + gstr2b_snap.safe_claimable_itc_table_4a5
        )

    return MonthlyCashMetricPoint(
        return_period=period,
        period_label=month_label(period),
        short_label=_short_month_label(period),
        cash_received_inr=cash_received,
        stuck_cod_inr=stuck_cod,
        cash_gst_due_inr=cash_gst_due,
        credit_left_inr=credit_left,
        credit_at_risk_inr=(
            _q(gstr2b_snap.at_risk_itc_missing_or_mismatch) if gstr2b_snap is not None else ZERO
        ),
        credit_with_suppliers_inr=(
            _q(sum((n.stuck_itc for n in gstr2b_snap.whatsapp_nudges), ZERO))
            if gstr2b_snap is not None
            else ZERO
        ),
        cash_gst_waiting_inr=self_paid_gst(month_ws.pending_bills),
        safe_end_state=month_ws.safe_end_state,
        has_sales_data=(sales_snap is not None or bool(mkt_runs)),
        has_bank_recon=(latest_bank is not None),
        has_gstr2b=(gstr2b_snap is not None),
    )


def build_monthly_dashboard(
    store: WorkspaceStore,
    *,
    compile_context_fn: Callable[[WorkspaceStore, str, UnifiedFilingPrepareRequest], dict[str, Any]],
    return_period: str = "",
    company_id: str | None = None,
    limit: int = 12,
) -> MonthlyDashboardResponse:
    """Compute 5-step Monthly Close status for the selected month and Cash metrics across months."""
    ws = store.get_workspace_state(company_id=company_id, return_period=return_period or None)
    cid = ws.active_company_id
    profile = ws.brand_profile

    periods_set: set[str] = {p for p in ws.available_return_periods if p}
    bank_all = store.list_bank_recon_runs(company_id=cid, limit=40)
    for b in bank_all:
        if b.return_period:
            periods_set.add(b.return_period)
    sales_months_list = store.list_sales_months(company_id=cid, selected=return_period, limit=24)
    sales_by_period = {m.return_period: m for m in sales_months_list}
    for p in sales_by_period:
        periods_set.add(p)

    g2b_list = store.list_gstr2b_months(company_id=cid, limit=24)
    g2b_by_period = {g.return_period: g for g in g2b_list}
    for p in g2b_by_period:
        periods_set.add(p)

    req_period = normalize_return_period(return_period)
    if req_period:
        active_period = req_period
        periods_set.add(active_period)
    elif periods_set:
        active_period = max(periods_set, key=_period_sort_key_asc)
    else:
        active_period = default_return_period()
        periods_set.add(active_period)

    ordered_desc = sorted(periods_set, key=_period_sort_key_asc, reverse=True)
    window_periods = sorted(
        list(dict.fromkeys([active_period, *ordered_desc[: max(1, limit)]])),
        key=_period_sort_key_asc,
    )

    series: list[MonthlyCashMetricPoint] = []
    active_month_ws = ws if ws.active_return_period == active_period else None
    active_compiled: dict[str, Any] | None = None

    for period in window_periods:
        m_ws = store.get_workspace_state(company_id=cid, return_period=period)
        try:
            c_ctx: dict[str, Any] | None = compile_context_fn(
                store, period, UnifiedFilingPrepareRequest(company_id=cid)
            )
        except ValueError:
            c_ctx = None
        if period == active_period:
            active_month_ws = m_ws
            active_compiled = c_ctx
        series.append(
            _cash_point_for_period(
                store=store,
                company_id=cid,
                period=period,
                month_ws=m_ws,
                gstr2b_snap=g2b_by_period.get(period),
                compiled_ctx=c_ctx,
            )
        )

    if active_month_ws is None:
        active_month_ws = ws
    close_bar = _build_close_bar(
        store=store,
        company_id=cid,
        return_period=active_period,
        month_ws=active_month_ws,
        sales_month=sales_by_period.get(active_period),
        gstr2b_snap=g2b_by_period.get(active_period),
        compiled_ctx=active_compiled,
    )
    current_metrics = next(
        (pt for pt in series if pt.return_period == active_period),
        series[-1],
    )
    gst_due = gst_due_date(active_period) if profile.brand_gstin.strip() else None
    return MonthlyDashboardResponse(
        company_id=cid,
        brand_name=profile.brand_name,
        active_return_period=active_period,
        active_period_label=month_label(active_period),
        available_periods=tuple(ordered_desc),
        close_bar=close_bar,
        current_metrics=current_metrics,
        monthly_series=tuple(series),
        gst_due_date=gst_due,
        gst_days_left=(gst_due - default_today_ist()).days if gst_due is not None else None,
    )
