"""Deterministic Batch Vendor Reminders & WhatsApp/Email Nudge Tracker.

Pure symbolic Decimal engine (zero AI/HTTP imports, zero floats).
Groups open GSTR-2B missing/mismatched bills by supplier, joins persisted nudge logs,
generates combined WhatsApp (wa.me) and Email (mailto:) messages per supplier, and flags
when a previously nudged supplier needs a follow-up (>= 3 days with credit still stuck).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Literal
from urllib.parse import quote

from src.engine.gst import _q
from src.engine.gstr2b import _norm_relaxed_inv
from src.engine.inbox_sales import format_inr
from src.schemas import (
    BatchVendorRemindersResponse,
    SupplierReminderGroup,
    SupplierReminderInvoice,
    VendorNudgeLogRecord,
    WorkspaceGSTR2BSnapshot,
    default_today_ist,
)

ZERO = Decimal("0.00")
FOLLOWUP_DAYS = 3
_IST = timezone(timedelta(hours=5, minutes=30))


def india_day(raw: str) -> date | None:
    """The day in India of a saved UTC time. After midnight there it is still yesterday in UTC."""
    try:
        moment = datetime.fromisoformat((raw or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        return moment.date()
    return moment.astimezone(_IST).date()


def nudge_status_for(
    last_nudged_at: str, today: date
) -> Literal["not_nudged", "nudged", "needs_followup"]:
    if not last_nudged_at:
        return "not_nudged"
    day = india_day(last_nudged_at)
    if day is not None and (today - day).days >= FOLLOWUP_DAYS:
        return "needs_followup"
    return "nudged"


def _supplier_key(vendor_gstin: str, vendor_name: str) -> str:
    g = (vendor_gstin or "").strip().upper()
    if g:
        return f"gstin:{g}"
    clean = " ".join((vendor_name or "").strip().lower().split())
    return f"name:{clean or 'unknown'}"


def _invoice_match_key(vendor_gstin: str, vendor_name: str, invoice_no: str) -> tuple[str, str]:
    return (_supplier_key(vendor_gstin, vendor_name), _norm_relaxed_inv(invoice_no))


def build_invoice_email_template(
    *,
    vendor_name: str,
    invoice_no: str,
    invoice_date: date | None,
    stuck_itc: Decimal,
    brand_name: str = "",
    brand_gstin: str = "",
    issue_status: str = "missing_in_2b",
) -> tuple[str, str, str]:
    """Return (subject, body, mailto_url) for a single supplier GST follow-up email."""
    brand_ref = f" ({brand_gstin})" if brand_gstin.strip() else ""
    sender_sig = brand_name.strip() or "Accounts Team"
    dt_str = invoice_date.isoformat() if invoice_date else "recent date"
    subject = f"GST Invoice {invoice_no} missing/mismatch in GSTR-2B — {format_inr(stuck_itc)} ITC pending"
    if issue_status == "missing_in_2b":
        issue_line = (
            f"Your GST invoice {invoice_no} dated {dt_str} is currently not reflecting in our GSTR-2B"
            f"{brand_ref}, blocking {format_inr(stuck_itc)} of input tax credit."
        )
        ask_line = "Could you please report this invoice in your GSTR-1 / IFF at the earliest?"
    else:
        issue_line = (
            f"Your GST invoice {invoice_no} dated {dt_str} shows a tax value mismatch in our GSTR-2B"
            f"{brand_ref}, keeping {format_inr(stuck_itc)} of input tax credit on hold."
        )
        ask_line = "Could you please verify and amend it in GSTR-1A / your next return?"
    body = (
        f"Hi {vendor_name} team,\n\n"
        f"{issue_line}\n\n"
        f"{ask_line}\n\n"
        f"Thanks,\n{sender_sig}"
    )
    mailto_url = f"mailto:?subject={quote(subject, safe='')}&body={quote(body, safe='')}"
    return subject, body, mailto_url


def _build_supplier_messages(
    *,
    vendor_name: str,
    invoices: Sequence[SupplierReminderInvoice],
    total_stuck: Decimal,
    brand_name: str,
    brand_gstin: str,
) -> tuple[str, str, str, str, str]:
    """Build combined WhatsApp & Email follow-up messages for one supplier."""
    brand_ref = f" (our GSTIN: {brand_gstin})" if brand_gstin.strip() else ""
    sender_sig = brand_name.strip() or "Accounts Team"
    if len(invoices) == 1:
        inv = invoices[0]
        dt_str = inv.invoice_date.isoformat() if inv.invoice_date else "recent date"
        wa_msg = (
            f"Hi {vendor_name} team, your GST invoice {inv.invoice_no} (dated {dt_str}) is "
            f"not matched in our GSTR-2B{brand_ref}, blocking {format_inr(total_stuck)} of our GST credit. "
            "Could you please upload/amend it in your GSTR-1 / IFF at the earliest?"
        )
        subj, body, mailto = build_invoice_email_template(
            vendor_name=vendor_name,
            invoice_no=inv.invoice_no,
            invoice_date=inv.invoice_date,
            stuck_itc=total_stuck,
            brand_name=brand_name,
            brand_gstin=brand_gstin,
            issue_status=inv.issue_status,
        )
        return wa_msg, f"https://wa.me/?text={quote(wa_msg, safe='')}", subj, body, mailto

    inv_bullets = "\n".join(
        f"- Invoice {inv.invoice_no}"
        + (f" ({inv.invoice_date.isoformat()})" if inv.invoice_date else "")
        + f": {format_inr(inv.stuck_itc)} GST"
        for inv in invoices
    )
    wa_msg = (
        f"Hi {vendor_name} team, {len(invoices)} of your GST invoices are missing or mismatched "
        f"in our GSTR-2B{brand_ref}, blocking {format_inr(total_stuck)} of our GST credit:\n"
        f"{inv_bullets}\n"
        "Could you please file/amend these in your GSTR-1 / IFF at the earliest?"
    )
    subj = (
        f"GST Follow-up: {len(invoices)} invoices pending in GSTR-2B "
        f"({format_inr(total_stuck)} ITC on hold)"
    )
    body = (
        f"Hi {vendor_name} team,\n\n"
        f"The following {len(invoices)} GST invoice(s) are missing or mismatched in our GSTR-2B"
        f"{brand_ref}, blocking {format_inr(total_stuck)} of input tax credit:\n\n"
        f"{inv_bullets}\n\n"
        "Could you please upload or amend these in your GSTR-1 / IFF at the earliest?\n\n"
        f"Thanks,\n{sender_sig}"
    )
    return (
        wa_msg,
        f"https://wa.me/?text={quote(wa_msg, safe='')}",
        subj,
        body,
        f"mailto:?subject={quote(subj, safe='')}&body={quote(body, safe='')}",
    )


def build_batch_vendor_reminders(
    gstr2b_months: Sequence[WorkspaceGSTR2BSnapshot],
    nudge_logs: Sequence[VendorNudgeLogRecord],
    *,
    brand_name: str = "",
    brand_gstin: str = "",
    as_of: date | None = None,
) -> BatchVendorRemindersResponse:
    """Group open GSTR-2B supplier reminders and attach nudge tracking status."""
    today = as_of or default_today_ist()

    logs_by_inv: dict[tuple[str, str], list[VendorNudgeLogRecord]] = {}
    logs_by_supplier: dict[str, list[VendorNudgeLogRecord]] = {}
    for log in nudge_logs:
        skey = _supplier_key(log.vendor_gstin, log.vendor_name)
        ikey = _invoice_match_key(log.vendor_gstin, log.vendor_name, log.invoice_no)
        logs_by_inv.setdefault(ikey, []).append(log)
        logs_by_supplier.setdefault(skey, []).append(log)

    # Deduplicate open reminders across checks while skipping invoices currently waiting on a typo near-match
    grouped_meta: dict[str, tuple[str, str]] = {}
    grouped_periods: dict[str, list[str]] = {}
    grouped_invoices: dict[str, list[SupplierReminderInvoice]] = {}
    # One bill can still be missing in the next month's file. It is one reminder, not two.
    seen_inv: set[tuple[str, str, date | None]] = set()
    for check in gstr2b_months:
        near_keys = {
            (sug.supplier_gstin.strip().upper(), _norm_relaxed_inv(sug.books_invoice_no))
            for sug in check.near_match_suggestions
        }
        for nudge in check.whatsapp_nudges:
            if (nudge.vendor_gstin.strip().upper(), _norm_relaxed_inv(nudge.invoice_no)) in near_keys:
                continue
            skey = _supplier_key(nudge.vendor_gstin, nudge.vendor_name)
            norm_inv = _norm_relaxed_inv(nudge.invoice_no)
            dedup = (skey, norm_inv, nudge.invoice_date)
            if dedup in seen_inv:
                continue
            seen_inv.add(dedup)

            inv_logs = sorted(
                logs_by_inv.get((skey, norm_inv), []),
                key=lambda r: r.nudged_at,
                reverse=True,
            )
            inv_item = SupplierReminderInvoice(
                return_period=check.return_period,
                invoice_no=nudge.invoice_no,
                invoice_date=nudge.invoice_date,
                issue_status=nudge.issue_status.value,
                stuck_itc=_q(nudge.stuck_itc),
                nudge_count=len(inv_logs),
                last_nudged_at=inv_logs[0].nudged_at if inv_logs else "",
                last_channel=inv_logs[0].channel.value if inv_logs else "",
            )
            grouped_meta.setdefault(
                skey, (nudge.vendor_name, nudge.vendor_gstin.strip().upper())
            )
            periods_list = grouped_periods.setdefault(skey, [])
            if check.return_period and check.return_period not in periods_list:
                periods_list.append(check.return_period)
            grouped_invoices.setdefault(skey, []).append(inv_item)

    suppliers: list[SupplierReminderGroup] = []
    for skey, (vname, vgstin) in grouped_meta.items():
        inv_list = grouped_invoices.get(skey, [])
        periods_list = grouped_periods.get(skey, [])
        total_stuck = _q(sum((inv.stuck_itc for inv in inv_list), ZERO))

        # Gather nudge logs strictly matching the currently open invoices for this supplier
        open_inv_keys = {_norm_relaxed_inv(inv.invoice_no) for inv in inv_list}
        matched_logs = [
            log
            for log in logs_by_supplier.get(skey, [])
            if _norm_relaxed_inv(log.invoice_no) in open_inv_keys
        ]
        matched_logs.sort(key=lambda r: r.nudged_at, reverse=True)
        nudge_count = len(matched_logs)
        last_nudged_at = matched_logs[0].nudged_at if matched_logs else ""
        last_channel = matched_logs[0].channel.value if matched_logs else ""
        channels_used = tuple(dict.fromkeys(log.channel.value for log in matched_logs))

        # A bill that turned up after the last message still has to be mentioned.
        status = nudge_status_for(last_nudged_at, today)
        if status == "nudged" and any(inv.nudge_count == 0 for inv in inv_list):
            status = "needs_followup"

        wa_msg, wa_url, email_subj, email_body, mailto = _build_supplier_messages(
            vendor_name=vname,
            invoices=inv_list,
            total_stuck=total_stuck,
            brand_name=brand_name,
            brand_gstin=brand_gstin,
        )
        suppliers.append(
            SupplierReminderGroup(
                supplier_key=skey,
                vendor_name=vname,
                vendor_gstin=vgstin,
                return_periods=tuple(periods_list),
                invoices=tuple(inv_list),
                invoice_count=len(inv_list),
                total_stuck_itc=total_stuck,
                nudge_status=status,
                nudge_count=nudge_count,
                last_nudged_at=last_nudged_at,
                last_channel=last_channel,
                channels_used=channels_used,
                whatsapp_message=wa_msg,
                wa_me_url=wa_url,
                email_subject=email_subj,
                email_body=email_body,
                mailto_url=mailto,
                recent_logs=tuple(matched_logs[:10]),
            )
        )

    # Sort: un-nudged first, then follow-up due, then already nudged; highest stuck ITC first
    status_order = {"not_nudged": 0, "needs_followup": 1, "nudged": 2}
    suppliers.sort(
        key=lambda g: (status_order.get(g.nudge_status, 9), -g.total_stuck_itc, g.vendor_name.lower())
    )

    not_nudged_count = sum(1 for s in suppliers if s.nudge_status == "not_nudged")
    followup_due_count = sum(1 for s in suppliers if s.nudge_status == "needs_followup")
    already_nudged_count = sum(1 for s in suppliers if s.nudge_status == "nudged")
    total_invoices = sum(s.invoice_count for s in suppliers)
    total_stuck_all = _q(sum((s.total_stuck_itc for s in suppliers), ZERO))

    batch_blocks = [
        f"[{s.vendor_name} — {format_inr(s.total_stuck_itc)}]\n{s.whatsapp_message}"
        for s in suppliers
        if s.nudge_status != "nudged"
    ]
    combined_text = "\n\n---\n\n".join(batch_blocks)

    if not suppliers:
        summary = "All supplier bills match your GSTR-2B — no supplier follow-ups needed."
    elif not_nudged_count == 0 and followup_due_count == 0:
        summary = (
            f"You reminded every supplier. {format_inr(total_stuck_all)} of GST credit waits for them to file."
        )
    else:
        pending_s = not_nudged_count + followup_due_count
        summary = (
            f"{pending_s} of {len(suppliers)} {'supplier' if len(suppliers) == 1 else 'suppliers'} "
            f"still {'needs' if pending_s == 1 else 'need'} a reminder. "
            f"{format_inr(total_stuck_all)} of GST credit is at risk."
        )

    return BatchVendorRemindersResponse(
        total_suppliers=len(suppliers),
        total_invoices=total_invoices,
        not_nudged_count=not_nudged_count,
        already_nudged_count=already_nudged_count,
        followup_due_count=followup_due_count,
        total_stuck_itc_inr=total_stuck_all,
        suppliers=tuple(suppliers),
        combined_batch_copy_text=combined_text,
        plain_english_summary=summary,
    )
