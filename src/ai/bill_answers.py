"""Answers about suppliers, their bills, the credit that is held back, and TDS."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal

from src.ai.answer_parts import (
    LIST_LINES,
    ZERO,
    Answer,
    bill_line,
    bills_total,
    capped,
    day_label,
    format_inr,
    held_line,
    month_bills,
    month_label,
    plural,
    reminder_line,
    sales_total,
    unnamed_held_line,
)
from src.ai.question_topics import (
    AD_BRANDS,
    BILL_KIND_WORDS,
    PAID_COMPANIES,
    FOOD_RE,
    asked_return_period,
    bill_kind,
    drop_this_month,
    name_words,
    suppliers_in,
    unknown_spend_word,
    words_of,
)
from src.schema import ChatBill, default_return_period

_BILL_LINES = 20
_DID_ALL_RE = re.compile(r"\b(?:did|have|has)\s+(?:all|every)\b")


def _named_suppliers(question: str, bills: tuple[ChatBill, ...]) -> list[str]:
    """The saved suppliers the question names. The most words in common wins."""
    asked = words_of(question)
    wanted = set(asked)
    for brand, names in AD_BRANDS.items():
        if brand in asked:
            wanted.update(names)
    # "Software" asks for a kind of bill, not for Razorpay Software Private Limited.
    kinds = {word for words in BILL_KIND_WORDS.values() for word in words}
    scores: dict[str, int] = {}
    for name in dict.fromkeys(bill.vendor_name for bill in bills):
        key = name_words(name) - kinds or name_words(name)
        if key & wanted:
            scores[name] = len(key & wanted)
    best = max(scores.values(), default=0)
    return [name for name, score in scores.items() if score == best]


def _by_supplier(bills: tuple[ChatBill, ...]) -> list[tuple[str, Decimal]]:
    totals: dict[str, Decimal] = {}
    for bill in bills:
        totals[bill.vendor_name] = totals.get(bill.vendor_name, ZERO) + bill.total_amount
    return sorted(totals.items(), key=lambda row: (-row[1], row[0]))


def _supplier_lines(bills: tuple[ChatBill, ...]) -> list[str]:
    return [f"- {name}: {format_inr(amount)}" for name, amount in _by_supplier(bills)[:5]]


def _waiting_note(bills: tuple[ChatBill, ...]) -> str:
    waiting = tuple(bill for bill in bills if bill.waiting)
    if not waiting:
        return ""
    verb = "is" if len(waiting) == 1 else "are"
    total = format_inr(bills_total(waiting))
    return f"{len(waiting)} of these, {total}, {verb} still waiting for your OK."


def _spend_on_kind(a: Answer, kind: str) -> str:
    scope = tuple(bill for bill in month_bills(a.facts) if bill.kind == kind)
    if not scope:
        return f"No {kind} bill is saved{a.of_month()}."
    total = format_inr(bills_total(scope))
    lines = [a.for_month(f"your saved {kind} bills add up to {total} (includes GST).")]
    lines += _supplier_lines(scope)
    a.cite(f"{kind.capitalize()} bills", total, "Saved bills")
    note = _waiting_note(scope)
    if note:
        lines.append(note)
    return "\n".join(lines)


def _spend(a: Answer) -> str:
    text = _spend_figures(a)
    if re.search(
        r"\bowe\w*\b|\boutstanding\b|\b(?:should\s+i|need\s+to|have\s+to)\s+pay\b",
        a.question.lower(),
    ):
        return f"Lemon does not track which bills you have paid.\n{text}"
    return text


def _spend_figures(a: Answer) -> str:
    facts = a.facts
    q = a.question.lower()
    month_only = bool(facts.named_period)
    names = _named_suppliers(q, facts.bills)
    asked = words_of(q)
    brand = next((word for word in PAID_COMPANIES if word in asked), "")
    if brand and not names:
        named = f" for {a.month()}" if month_only else " yet"
        return f"No saved bill from {brand.title()}{named}."
    kind = "" if names else bill_kind(q)
    if kind:
        return _spend_on_kind(a, kind)
    thing = "" if names else unknown_spend_word(q)
    cannot_sort = [f'Lemon cannot sort your bills by "{thing}".'] if thing else []
    who = " from " + " and ".join(names) if names else ""
    scope = facts.bills if names and not month_only else month_bills(facts)
    if names:
        scope = tuple(bill for bill in scope if bill.vendor_name in names)
    if names and not month_only:
        total = format_inr(bills_total(scope))
        lines = [f"Your saved bills{who} add up to {total} (includes GST)."]
        lines += _gst_of_bills(q, scope)
        by_month: dict[str, Decimal] = {}
        for bill in scope:
            by_month[bill.return_period] = (
                by_month.get(bill.return_period, ZERO) + bill.total_amount
            )
        ordered = sorted(by_month, key=lambda p: (p[2:], p[:2]), reverse=True)
        lines += capped([f"- {month_label(p)}: {format_inr(by_month[p])}" for p in ordered])
        a.cite(f"Bills{who}", total, "Saved bills")
    else:
        label = a.month()
        if not scope:
            return " ".join([*cannot_sort, f"No bills{who} are saved{a.of_month()}."])
        total = format_inr(bills_total(scope))
        of_month = f"{label} " if label else ""
        lines = [
            *cannot_sort,
            f"Your saved {of_month}bills{who} add up to {total} (includes GST).",
        ]
        lines += _gst_of_bills(q, scope) if names else _supplier_lines(scope)
        a.cite(f"Bills{who}", total, "Saved bills")
    note = _waiting_note(scope)
    if note:
        lines.append(note)
    return "\n".join(lines)


def _gst_of_bills(question: str, scope: tuple[ChatBill, ...]) -> list[str]:
    """The GST printed on a supplier's bills, when the words ask for GST."""
    if not re.search(r"\b(?:gst|tax)\b", question):
        return []
    return [f"- GST on them: {format_inr(sum((bill.gst for bill in scope), ZERO))}."]


def _top_suppliers(a: Answer) -> str:
    month_only = bool(a.facts.named_period)
    scope = month_bills(a.facts) if month_only else a.facts.bills
    if not scope:
        return f"No bills are saved{a.of_month()}." if month_only else "No bills are saved yet."
    head = "Your biggest suppliers by saved bills"
    head += a.of_month() if month_only else ", all months together"
    rows = _by_supplier(scope)[:5]
    a.cite("Top supplier bills", format_inr(rows[0][1]), "Saved bills")
    return "\n".join([f"{head}:"] + [f"- {name}: {format_inr(amount)}" for name, amount in rows])


def _bill_list(a: Answer) -> str:
    """One line for each saved bill of the month, or of one supplier."""
    names = _named_suppliers(a.question.lower(), a.facts.bills)
    every_month = bool(names) and not a.facts.named_period
    scope = a.facts.bills if every_month else month_bills(a.facts)
    if names:
        scope = tuple(bill for bill in scope if bill.vendor_name in names)
    who = " from " + " and ".join(names) if names else ""
    when = "" if every_month else a.of_month()
    if not scope:
        return f"No bills{who} are saved{when or ' yet'}."
    total = format_inr(bills_total(scope))
    if re.search(r"\btotal\b|\bhow\s+much\b", a.question.lower()):
        month = f"{a.label} " if when else ""
        lines = [f"Your saved {month}bills{who} add up to {total} (includes GST):"]
    else:
        count = plural(len(scope), "bill is", "bills are")
        lines = [f"{count} saved{who}{when}, {total} in all (includes GST):"]
    rows = sorted(
        scope, key=lambda b: (b.invoice_date is None, str(b.invoice_date), b.vendor_name)
    )
    for bill in rows:
        number = f"invoice {bill.invoice_no}" if bill.invoice_no else "no invoice number"
        dated = day_label(bill.invoice_date) if bill.invoice_date else "no date"
        waiting = " (waiting for your OK)" if bill.waiting else ""
        lines.append(
            f"- {bill.vendor_name}, {number}, {dated}: {format_inr(bill.total_amount)}{waiting}"
        )
    a.cite(f"Bills{who}", total, "Saved bills")
    return "\n".join(capped(lines, _BILL_LINES + 1))


def _profit(a: Answer) -> str:
    facts = a.facts
    bills = bills_total(month_bills(facts))
    has_sales = facts.sales is not None or bool(facts.marketplaces)
    lines = ["Lemon does not calculate your profit."]
    label = a.month()
    if not has_sales and bills == ZERO:
        lines.append(f"No sales or bills are saved{a.of_month() or ' yet'}.")
        return "\n".join(lines)
    lines.append(f"For {label}:" if label else "From your saved files:")
    if has_sales:
        sales = format_inr(sales_total(facts))
        lines.append(f"- Sales after returns: {sales} (includes GST).")
        a.cite("Sales after returns", sales, "Sales files")
    if bills > ZERO:
        lines.append(f"- Supplier bills: {format_inr(bills)} (includes GST).")
        a.cite("Supplier bills", format_inr(bills), "Saved bills")
    return "\n".join(lines)


def _sec17(a: Answer) -> str:
    blocked = [bill for bill in a.facts.bills if bill.blocked]
    start = "No. " if FOOD_RE.search(a.question.lower()) else ""
    lines = [
        f"{start}GST on food, staff meals and personal spending cannot be claimed "
        "(Section 17(5))."
    ]
    total = sum((bill.blocked_gst for bill in blocked), ZERO)
    if total > ZERO:
        lines.append(f"On your saved bills, {format_inr(total)} of GST is kept out of your claim:")
        lines += capped(
            [
                f"- {bill.vendor_name} (invoice {bill.invoice_no or 'without number'}"
                + (f", {month_label(bill.return_period)}" if bill.return_period else "")
                + f", total {format_inr(bill.total_amount)}): {format_inr(bill.blocked_gst)} GST"
                for bill in blocked
            ]
        )
        a.cite("Table 4(B)(1), blocked credit", format_inr(total), "Saved bills")
    return "\n".join(lines)


def _reverse_charge(a: Answer) -> str:
    bills = month_bills(a.facts)
    names = suppliers_in(a.question, tuple(bill.vendor_name for bill in a.facts.bills))
    if names:
        bills = tuple(bill for bill in bills if bill.vendor_name in names)
    charged = [bill for bill in bills if bill.reverse_charge]
    noted = [bill for bill in bills if bill.tds_note]
    lines: list[str] = []
    if charged:
        total = sum((bill.reverse_charge_gst for bill in charged), ZERO)
        lines.append(
            f"GST you pay yourself (reverse charge){a.of_month()} is {format_inr(total)}. "
            "You claim it back in the same return."
        )
        a.cite("Table 3.1(d), GST you pay yourself", format_inr(total), "Saved bills")
        for bill in charged:
            credit_table = "Table 4(A)(2)" if bill.imported_service else "Table 4(A)(3)"
            if bill.booked:
                status = "booked"
            elif bill.imported_service:
                status = "waiting in To-Do: confirm the exchange rate"
            else:
                status = "waiting in To-Do for your approval"
            detail = format_inr(bill.taxable_value)
            if bill.imported_service and bill.usd_amount > ZERO and bill.fx_rate > ZERO:
                detail = f"{bill.currency} {bill.usd_amount} at Rs {bill.fx_rate} = {detail}"
            lines.append(
                f"- {bill.vendor_name} ({detail}): "
                f"{format_inr(bill.reverse_charge_gst)} GST ({status})"
            )
            a.cite(
                f"{credit_table}, {bill.vendor_name}",
                format_inr(bill.reverse_charge_gst),
                "Saved bills",
            )
    else:
        lines.append(f"No bill with reverse charge is saved{a.of_month()}.")
    if noted:
        lines.append("TDS notes on your ad bills:")
        lines += [f"- {bill.vendor_name} ({bill.invoice_no}): {bill.tds_note}" for bill in noted]
    return "\n".join(lines)


def _held(a: Answer) -> str:
    """What the GSTR-2B check of the month does not count, and why."""
    credit = a.facts.credit
    if credit is None:
        state = "could not be read" if a.facts.credit_file_unreadable else "is not uploaded yet"
        return (
            f"Your GST credit file (GSTR-2B){a.of_month()} {state}, so Lemon cannot say what "
            "is held."
        )
    if credit.held_total <= ZERO:
        lines = [f"No GST credit is held{a.of_month()}."]
        check = a.ws.latest_gstr2b_recon
        if check is not None and check.at_risk_itc_missing_or_mismatch > ZERO:
            elsewhere = format_inr(check.at_risk_itc_missing_or_mismatch)
            lines.append(
                f"{elsewhere} is held in other months. Ask \"Which suppliers hold up my GST "
                "credit?\""
            )
        return "\n".join(lines)
    total = format_inr(credit.held_total)
    a.cite("Held GST credit", total, "GSTR-2B")
    unnamed = credit.held_total - sum((item.amount for item in credit.held), ZERO)
    if len(credit.held) == 1 and unnamed <= ZERO:
        only = held_line(credit.held[0]).removeprefix("- ")
        label = a.month()
        return f"{only}\nIt is GST credit for {label}." if label else only
    lines = [a.for_month(f"{total} of GST credit is held:")]
    lines += capped([held_line(item) for item in credit.held])
    if unnamed > ZERO:
        lines.append(unnamed_held_line(unnamed))
    return "\n".join(lines)


def _supplier_held(a: Answer) -> str:
    """Held credit and waiting bills of the supplier the question names."""
    names = _named_suppliers(a.question.lower(), a.facts.bills)
    wanted = set().union(*(name_words(name) for name in names))
    check = a.ws.latest_gstr2b_recon
    nudges = [
        nudge
        for nudge in (check.whatsapp_nudges if check is not None else ())
        if name_words(nudge.vendor_name) & wanted
    ]
    reminded = {nudge.invoice_no.strip().upper() for nudge in nudges}
    month_held = a.facts.credit.held if a.facts.credit is not None else ()
    others = {
        (item.supplier_name, item.invoice_no): item
        for item in (*month_held, *a.facts.held_other)
        if name_words(item.supplier_name) & wanted
        and item.invoice_no.strip().upper() not in reminded
    }
    total = sum((nudge.stuck_itc for nudge in nudges), ZERO) + sum(
        (item.amount for item in others.values()), ZERO
    )
    waiting = tuple(b for b in a.facts.bills if b.waiting and b.vendor_name in names)
    who = " and ".join(names)
    held_lines: list[str] = []
    if total > ZERO:
        a.cite(f"Held GST credit from {who}", format_inr(total), "GSTR-2B")
        held_lines.append(f"GST credit held from {who}: {format_inr(total)}.")
        held_lines += [reminder_line(nudge) for nudge in nudges]
        held_lines += [held_line(item) for item in others.values()]
    waiting_lines: list[str] = []
    if waiting:
        count = plural(len(waiting), "bill", "bills")
        waiting_lines.append(f"{count} from {who} waiting for your OK in To-Do:")
        waiting_lines += capped([f"- {bill_line(bill)}" for bill in waiting], LIST_LINES)
    if re.search(r"\bapprov\w*|\byour\s+ok\b", a.question.lower()):
        first = waiting_lines or [f"No bill from {who} is waiting for your OK."]
        return "\n".join([*first, *held_lines])
    if held_lines or waiting_lines:
        return "\n".join([*held_lines, *waiting_lines])
    return "\n".join(_nothing_held(a, names, who))


def _nothing_held(a: Answer, names: list[str], who: str) -> list[str]:
    """No credit is held: say whether a GST credit file (GSTR-2B) of the bills' months says so."""
    periods = {bill.return_period for bill in a.facts.bills if bill.vendor_name in names}
    if a.facts.named_period in periods:
        periods = {a.facts.named_period}
    checked = {month.period for month in a.facts.months if month.has_credit_file}
    lines: list[str] = []
    for known, start in ((True, f"No GST credit from {who} is held"), (False, "")):
        months = sorted(
            (period for period in periods if period and (period in checked) == known),
            key=lambda period: (period[2:], period[:2]),
        )
        if not months:
            continue
        label = " and ".join(month_label(period) for period in months[-2:])
        if known:
            lines.append(f"{start} in {label}, going by your GST credit file (GSTR-2B).")
        else:
            lines.append(
                f"Your GST credit file (GSTR-2B) for {label} is not uploaded yet, so Lemon cannot "
                f"say whether {who} has reported your bill."
            )
    return lines or [f"Nothing from {who} is held or waiting."]


def _vendor(a: Answer) -> str:
    """Suppliers holding up credit, across all months, with a reason for every amount."""
    g2b = a.ws.latest_gstr2b_recon
    if g2b is None:
        a.cite("GSTR-2B", "Not uploaded yet", "GSTR-2B")
        return (
            "No GST credit file (GSTR-2B) is uploaded yet. Upload it in Money & Tax, Monthly "
            "Filing so Lemon can list the suppliers who have not reported your invoices."
        )
    extra = (
        f"Good news too: {format_inr(g2b.unbooked_only_in_2b_itc)} of extra supplier credit is "
        "in your GST credit file, for bills you have not added yet."
        if g2b.unbooked_only_in_2b_itc > ZERO
        else ""
    )
    at_risk = g2b.at_risk_itc_missing_or_mismatch
    nudges = g2b.whatsapp_nudges
    others = a.facts.held_other
    did_all = bool(_DID_ALL_RE.search(a.question.lower()))
    if at_risk <= ZERO and not nudges and not others:
        start = "Yes. " if did_all else ""
        text = f"{start}No registered supplier is holding up your GST credit right now."
        return f"{text} {extra}".strip()
    a.cite("At-Risk Supplier Credit", format_inr(at_risk), "GSTR-2B")
    lines: list[str] = []
    if nudges:
        a.cite("WhatsApp Nudges", f"{len(nudges)} ready", "GSTR-2B")
        start = "No. " if did_all else ""
        lines.append(
            f"{start}These supplier GSTR-1 issues are holding up your GST credit right now "
            f"({format_inr(at_risk)} is not counted yet in all):"
        )
        lines += [reminder_line(nudge) for nudge in nudges]
    else:
        lines.append(
            f"No supplier needs a reminder right now, but {format_inr(at_risk)} of GST credit "
            "is still not counted:"
        )
    lines += capped([held_line(item) for item in others])
    named = sum((nudge.stuck_itc for nudge in nudges), ZERO) + sum(
        (item.amount for item in others), ZERO
    )
    if at_risk - named > ZERO:
        lines.append(unnamed_held_line(at_risk - named))
    if nudges:
        lines.append("Open Money & Tax, Monthly Filing, GSTR-2B to send WhatsApp reminders.")
    if extra:
        lines.append(extra)
    return "\n".join(lines)


def _tds(a: Answer) -> str:
    facts = a.facts
    if facts.todo is None:
        return "Open Money & Tax to see the TDS you have saved."
    entries = facts.tds
    if not entries:
        current = default_return_period(facts.today)
        previous = default_return_period(facts.today.replace(day=1) - timedelta(days=1))
        named = asked_return_period(drop_this_month(a.question), today=facts.today, default="")
        if not named and not {current, previous} & set(facts.tds_months):
            return f"No TDS is saved for {month_label(current)} or {month_label(previous)}."
        return f"No TDS is saved for {a.month()}."
    total = sum((entry.amount for entry in entries), ZERO)
    due = min((entry.due_date for entry in entries if entry.due_date), default=None)
    if due is None:
        when = "It is due on the 7th of the next month (March: 30 April)."
    elif due >= facts.today:
        when = f"It is due on {day_label(due)}."
    else:
        when = f"It was due on {day_label(due)}. If it is not paid yet, pay it now."
    a.cite("TDS to deposit", format_inr(total), "TDS register")
    lines = [f"TDS saved for {a.month()} is {format_inr(total)}. {when}"]
    lines += capped([f"- {entry.vendor_name}: {format_inr(entry.amount)}" for entry in entries])
    return "\n".join(lines)


BILL_WRITERS: dict[str, Callable[[Answer], str | None]] = {
    "bill_list": _bill_list,
    "held": _held,
    "profit": _profit,
    "reverse_charge": _reverse_charge,
    "sec17": _sec17,
    "spend": _spend,
    "supplier_held": _supplier_held,
    "tds": _tds,
    "top_suppliers": _top_suppliers,
    "vendor": _vendor,
}
