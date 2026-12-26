"""Deterministic Proactive Local Deadline Nudge Engine (5 days before 7th, 11th, 14th & 20th).

Pure symbolic Decimal engine (zero AI/HTTP imports, zero floats).
Evaluates the 4 monthly Indian D2C statutory checkpoints:
- 7th  : TDS Deposit (ITNS 281; special April 30 rule for March TDS under Income Tax Rule 30)
- 11th : GSTR-1 Sales Return
- 14th : GSTR-2B Supplier Credit Check
- 20th : GSTR-3B Tax Payment & Return Filing
Shows gentle, snoozable local reminders strictly within the 5-day advance window
(0 <= days_remaining <= 5), hydrated with live workspace readiness.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from decimal import Decimal

from src.engine.gst import _q
from src.engine.inbox_sales import MONTH_NAMES, format_inr
from src.schemas import (
    DeadlineNudgeItem,
    DeadlineNudgeKind,
    DeadlineNudgesResponse,
    EntityType,
    ExpenseCategory,
    StoredPurchaseBill,
    WorkspaceGSTR2BSnapshot,
    WorkspaceSalesMonth,
    WorkspaceStateResponse,
    default_today_ist,
)

ZERO = Decimal("0.00")
ONE_CRORE = Decimal("10000000.00")
DEFAULT_WINDOW_DAYS = 5


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    y, m_zero = divmod(total, 12)
    return y, m_zero + 1


def gst_due_date(period: str) -> date:
    """When GSTR-3B of a month (MMYYYY) is due: the 20th of the next month."""
    year, month = _shift_month(int(period[2:]), int(period[:2]), 1)
    return date(year, month, 20)


def self_paid_gst(bills: Iterable[StoredPurchaseBill]) -> Decimal:
    """GST the founder pays to the government on these bills, not to the supplier."""
    return _q(
        sum(
            (
                bill.result.rcm_igst_payable
                + bill.result.rcm_cgst_payable
                + bill.result.rcm_sgst_payable
                for bill in bills
            ),
            ZERO,
        )
    )


def _month_label(year: int, month: int) -> str:
    return f"{MONTH_NAMES[month - 1]} {year}"


def _due_day_text(days_remaining: int, due_dt: date) -> str:
    short_date = f"{due_dt.day} {MONTH_NAMES[due_dt.month - 1][:3]}"
    if days_remaining == 0:
        return f"today ({short_date})"
    if days_remaining == 1:
        return f"tomorrow ({short_date})"
    return f"in {days_remaining} days ({short_date})"


def _has_tds_applicability(
    ws: WorkspaceStateResponse,
    *,
    has_tds_activity: bool,
) -> bool:
    profile = ws.brand_profile
    if has_tds_activity:
        return True
    if profile.entity_type != EntityType.PROPRIETORSHIP:
        return True
    if _q(profile.prior_fy_turnover_inr) > ONE_CRORE:
        return True
    for bill in (*ws.verified_bills, *ws.pending_bills):
        if bill.result.category == ExpenseCategory.META_ADS_SERVICE:
            return True
    return False


def _is_dismissed(nudge_key: str, dismissed_map: Mapping[str, str], as_of: date) -> tuple[bool, str]:
    raw_until = (dismissed_map.get(nudge_key) or "").strip()
    if not raw_until:
        return False, ""
    try:
        until_dt = date.fromisoformat(raw_until[:10])
    except ValueError:
        return False, ""
    if as_of < until_dt:
        return True, until_dt.isoformat()
    return False, ""


def build_deadline_nudges(
    ws: WorkspaceStateResponse,
    *,
    as_of: date | None = None,
    window_days: int = DEFAULT_WINDOW_DAYS,
    dismissed_map: Mapping[str, str] | None = None,
    has_tds_activity: bool = False,
    sales_months: Sequence[WorkspaceSalesMonth] = (),
    gstr2b_months: Sequence[WorkspaceGSTR2BSnapshot] = (),
    tds_by_period: Mapping[str, Decimal] | None = None,
) -> DeadlineNudgesResponse:
    """Compute gentle local deadline reminders within 5 days before 7th, 11th, 14th, and 20th."""
    today = as_of or default_today_ist()
    win = max(1, min(int(window_days), 15))
    dismissals = dismissed_map or {}
    profile = ws.brand_profile

    needs_onboarding = (
        not ws.is_sample_company
        and not profile.brand_name.strip()
        and not profile.brand_gstin.strip()
    )
    if needs_onboarding:
        return DeadlineNudgesResponse(
            as_of_date=today,
            window_days=win,
            plain_english_summary="Finish setting up your business details to turn on filing reminders.",
        )

    gst_registered = bool(profile.brand_gstin.strip())
    tds_applicable = _has_tds_applicability(ws, has_tds_activity=has_tds_activity)
    sales_periods = {m.return_period for m in sales_months if m.return_period}
    if ws.latest_sales_recon and ws.latest_sales_recon.return_period:
        sales_periods.add(ws.latest_sales_recon.return_period)
    g2b_periods = {g.return_period for g in gstr2b_months if g.return_period}
    if ws.latest_gstr2b_recon and ws.latest_gstr2b_recon.return_period:
        g2b_periods.add(ws.latest_gstr2b_recon.return_period)

    # Candidate tax periods: previous month (due this month) and current month (due next month)
    tax_months: list[tuple[int, int]] = [
        _shift_month(today.year, today.month, -1),
        (today.year, today.month),
    ]
    # Also include March when today is in April (for April 30 March TDS Rule 30 deadline)
    if today.month == 4 and (today.year, 3) not in tax_months:
        tax_months.insert(0, (today.year, 3))

    upcoming_by_kind: dict[DeadlineNudgeKind, DeadlineNudgeItem] = {}

    for tax_y, tax_m in tax_months:
        period = f"{tax_m:02d}{tax_y:04d}"
        m_label = _month_label(tax_y, tax_m)
        due_y, due_m = _shift_month(tax_y, tax_m, 1)

        candidates: list[tuple[DeadlineNudgeKind, date, str, str, str, str, str, str]] = []

        if tds_applicable:
            tds_due = date(tax_y, 4, 30) if tax_m == 3 else date(due_y, due_m, 7)
            tds_when = _due_day_text((tds_due - today).days, tds_due)
            tds_held = _q((tds_by_period or {}).get(period, ZERO))
            tds_desc = (
                f"Pay the {format_inr(tds_held)} of TDS you held back in {m_label} with Challan 281. "
                "Late payment costs 1.5% a month."
                if tds_held > ZERO
                else f"Lemon has no TDS recorded for {m_label}. If you held any back, pay it with "
                "Challan 281. Late payment costs 1.5% a month."
            )
            candidates.append(
                (
                    DeadlineNudgeKind.TDS_7TH,
                    tds_due,
                    f"TDS deposit for {m_label} is due {tds_when}",
                    tds_desc,
                    "money",
                    "tds",
                    "Open TDS",
                    f"ITNS 281 ({period}) | Rule 30 due date {tds_due.isoformat()}",
                )
            )

        if gst_registered:
            g1_due = date(due_y, due_m, 11)
            g1_when = _due_day_text((g1_due - today).days, g1_due)
            g1_desc = (
                f"Your {m_label} sales are saved — review and export GSTR-1 JSON."
                if period in sales_periods
                else f"Sync or upload your {m_label} sales files so GSTR-1 is ready on time."
            )
            candidates.append(
                (
                    DeadlineNudgeKind.GSTR1_11TH,
                    g1_due,
                    f"GSTR-1 for {m_label} is due {g1_when}",
                    g1_desc,
                    "money",
                    "filing",
                    "Open Monthly Filing",
                    f"GSTR-1 ({period}) | CGST Sec 37 due date {g1_due.isoformat()}",
                )
            )

            g2b_due = date(due_y, due_m, 14)
            g2b_when = _due_day_text((g2b_due - today).days, g2b_due)
            g2b_desc = (
                f"Your {m_label} GSTR-2B file is already uploaded — check any remaining supplier nudges."
                if period in g2b_periods
                else f"GSTR-2B generates on the 14th — download and upload your {m_label} GSTR-2B JSON to lock in safe GST credit."
            )
            candidates.append(
                (
                    DeadlineNudgeKind.GSTR2B_14TH,
                    g2b_due,
                    f"GSTR-2B check for {m_label} is coming up {g2b_when}",
                    g2b_desc,
                    "money",
                    "filing",
                    "Check GSTR-2B",
                    f"GSTR-2B / IMS ({period}) | 14th generation window {g2b_due.isoformat()}",
                )
            )

            g3b_due = gst_due_date(period)
            g3b_when = _due_day_text((g3b_due - today).days, g3b_due)
            waiting = sum(1 for bill in ws.pending_bills if bill.return_period == period)
            pending_bills_note = (
                f"{waiting} {m_label} {'bill waits' if waiting == 1 else 'bills wait'} in To-Do. "
                if waiting
                else ""
            )
            reverse_charge = self_paid_gst(
                bill for bill in ws.verified_bills if bill.return_period == period
            )
            rcm_note = (
                f"Includes {format_inr(reverse_charge)} reverse-charge GST paid in cash. "
                if reverse_charge > ZERO
                else ""
            )
            g3b_desc = (
                f"{pending_bills_note}{rcm_note}Review your net GST payable and export GSTR-3B for {m_label}."
            ).strip()
            candidates.append(
                (
                    DeadlineNudgeKind.GSTR3B_20TH,
                    g3b_due,
                    f"GSTR-3B payment & filing for {m_label} is due {g3b_when}",
                    g3b_desc,
                    "money",
                    "filing",
                    "Open Monthly Filing",
                    f"GSTR-3B ({period}) | CGST Sec 39 due date {g3b_due.isoformat()}",
                )
            )

        for kind, due_dt, title, desc, nav, tab, act_lbl, ca_det in candidates:
            days_rem = (due_dt - today).days
            if days_rem < 0:
                continue
            nudge_key = f"{kind.value}:{period}"
            dismissed, dismissed_until = _is_dismissed(nudge_key, dismissals, today)
            item = DeadlineNudgeItem(
                nudge_key=nudge_key,
                kind=kind,
                title=title,
                description=desc,
                due_date=due_dt,
                days_remaining=days_rem,
                return_period=period,
                severity="warning" if days_rem <= 2 else "info",
                action_nav="todo" if nav == "todo" else "money",
                action_tab=tab,
                action_label=act_lbl,
                is_dismissed=dismissed,
                dismissed_until=dismissed_until,
                ca_technical_details=ca_det,
            )
            prev = upcoming_by_kind.get(kind)
            if prev is None or item.due_date < prev.due_date:
                upcoming_by_kind[kind] = item

    upcoming_schedule = sorted(
        upcoming_by_kind.values(),
        key=lambda it: (it.days_remaining, it.due_date, it.kind.value),
    )
    active_nudges = [
        it
        for it in upcoming_schedule
        if 0 <= it.days_remaining <= win and not it.is_dismissed
    ]

    if active_nudges:
        summary = active_nudges[0].title + "."
    elif upcoming_schedule:
        nxt = upcoming_schedule[0]
        summary = f"No urgent deadline in the next {win} days. Next up: {nxt.title}."
    else:
        summary = "No statutory deadlines scheduled right now."

    return DeadlineNudgesResponse(
        as_of_date=today,
        window_days=win,
        active_count=len(active_nudges),
        active_nudges=tuple(active_nudges),
        upcoming_schedule=tuple(upcoming_schedule),
        plain_english_summary=summary,
    )
