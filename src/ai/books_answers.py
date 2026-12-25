"""Plain answers about the founder's own books, written from the facts of one named month.

This module only words facts. It never reads the database and never works out tax: the API
layer collects a ChatMonthFacts. A direct caller that has only a workspace gets the facts
that workspace can show.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal

from src.ai.answer_parts import (
    LIST_LINES,
    ZERO,
    Answer,
    BooksAnswer,
    bill_line,
    bills_total,
    capped,
    claimable_credit,
    day_label,
    format_inr,
    gst_on_sales,
    gst_split_lines,
    held_line,
    month_bills,
    month_label,
    period_label,
    plural,
    reverse_charge_credit,
    rupees_text,
    sales_total,
    unnamed_held_line,
)
from src.ai.bill_answers import BILL_WRITERS
from src.ai.question_topics import (
    WEIGHT_RE,
    GST_ON_SALES_RE,
    MARKETPLACE_RE,
    ORDER_RE,
    DAY_TOPICS,
    as_one_person,
    months_asked,
    not_worked_out,
    period_months,
    question_topics,
    single_day_period,
    words_of,
)
from src.schema import (
    ChatBill,
    ChatCreditFigures,
    ChatMarketplaceFigures,
    ChatMonthFacts,
    ChatMonthSummary,
    ChatSalesFigures,
    ExpenseCategory,
    PurchaseBillResult,
    ReverseChargeKind,
    SafeEndState,
    StoredPurchaseBill,
    WorkspaceStateResponse,
    default_return_period,
    default_today_ist,
)

BOOKS_SUMMARY_START = "Here is what your books show"

_TODO_LINES = 6
_BILL_KINDS = {
    ExpenseCategory.INVENTORY_GOODS: "stock",
    ExpenseCategory.PACKAGING_GOODS: "packaging",
    ExpenseCategory.META_ADS_SERVICE: "ads",
    ExpenseCategory.LOGISTICS_SERVICE: "courier",
    ExpenseCategory.PAYMENT_GATEWAY_SERVICE: "payment gateway",
    ExpenseCategory.FOREIGN_SAAS_RCM: "software",
    ExpenseCategory.BLOCKED_SEC_17_5: "food and personal",
}
PAID_RE = re.compile(
    r"\bdid\s+i\s+pay\b|\bhave\s+i\s+(?:already\s+)?paid\b|"
    r"\b(?:is|was|has|been)\b(?!.*\bto\s+be\b).*\bpaid\b"
)
CANNOT_SEE_PAYMENT = "Lemon cannot see what you paid. The GST portal shows it."
_APPROVAL_RE = re.compile(r"\bapprov\w*|\byour\s+ok\b")
_FIRST_RE = re.compile(r"\bfirst\b|\bnext\b")
_MONEY_RE = re.compile(r"\b(?:bank|paid|pay|payment|money|reach\w*|receiv\w*|settl\w*)\b")


# ---------------------------------------------------------------------------
# Facts from a workspace alone
# ---------------------------------------------------------------------------


def _bill_fact(stored: StoredPurchaseBill, *, waiting: bool) -> ChatBill:
    result: PurchaseBillResult = stored.result
    imported = result.rcm_kind == ReverseChargeKind.IMPORT_OF_SERVICES or (
        (result.currency or "INR").strip().upper() != "INR" and result.usd_amount > ZERO
    )
    return ChatBill(
        bill_id=stored.bill_id,
        vendor_name=result.vendor_name or stored.bill_id,
        invoice_no=result.invoice_no,
        invoice_date=result.invoice_date,
        return_period=stored.return_period,
        total_amount=result.total_amount,
        taxable_value=result.taxable_value,
        gst=result.cgst + result.sgst + result.igst,
        blocked_gst=result.blocked_itc,
        blocked=result.sec_17_5_blocked,
        reverse_charge=result.is_rcm,
        reverse_charge_gst=(
            result.rcm_igst_payable + result.rcm_cgst_payable + result.rcm_sgst_payable
        ),
        imported_service=imported,
        currency=result.currency or "INR",
        usd_amount=result.usd_amount,
        fx_rate=result.fx_rate,
        booked=result.posted_to_ledger,
        waiting=waiting,
        kind=_BILL_KINDS.get(result.category, "other"),
        description=result.description or "",
        tax_code=result.hsn_or_sac or "",
        is_credit_note=result.is_credit_note,
        stopped=result.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK,
        summary=result.plain_english_summary,
        tds_note=result.tds_194c_advisory or "",
    )


def bill_facts(ws: WorkspaceStateResponse) -> tuple[ChatBill, ...]:
    return tuple(
        [_bill_fact(bill, waiting=True) for bill in ws.pending_bills]
        + [_bill_fact(bill, waiting=False) for bill in ws.verified_bills]
    )


def facts_from_workspace(
    ws: WorkspaceStateResponse,
    *,
    sales_gst_payable: Decimal | None = None,
    prepaid_settled_net_total: Decimal | None = None,
) -> ChatMonthFacts:
    """What a workspace alone shows: its latest files and its bills, nothing across months."""
    sales = ws.latest_sales_recon
    g2b = ws.latest_gstr2b_recon
    period = (
        ws.active_return_period
        or (sales.return_period if sales is not None else "")
        or (g2b.return_period if g2b is not None else "")
    )
    credit = None
    if g2b is not None:
        credit = ChatCreditFigures(
            claimable_from_suppliers=g2b.safe_claimable_itc_table_4a5,
            claimable_self_paid_imports=g2b.rcm_itc_table_4a2,
            claimable_self_paid_india=g2b.rcm_itc_table_4a3,
            held_total=g2b.at_risk_itc_missing_or_mismatch,
            not_allowed=g2b.ineligible_itc_table_4d1,
            not_in_books=g2b.unbooked_only_in_2b_itc,
        )
    figures = None
    if sales is not None:
        figures = ChatSalesFigures(
            sales_after_returns=sales.net_gst_sales_total,
            refunds_total=sales.rto_credit_notes_total,
            bank_received=sales.bank_received_total,
            razorpay_net=prepaid_settled_net_total,
            cod_pending=sales.cod_pending_total,
            weight_dispute=sales.weight_discrepancy_total,
        )
    return ChatMonthFacts(
        brand_name=ws.brand_profile.brand_name,
        today=default_today_ist(),
        period=period,
        state=ws.safe_end_state,
        sales=figures,
        sales_gst_payable=sales_gst_payable,
        credit=credit,
        bills=bill_facts(ws),
    )


# ---------------------------------------------------------------------------
# Answers
# ---------------------------------------------------------------------------


def _todo(a: Answer) -> str:
    facts = a.facts
    if facts.todo is None:
        waiting = [bill for bill in facts.bills if bill.waiting]
        a.cite("Waiting in To-Do", f"{len(waiting)} waiting", "Saved bills")
        if not waiting:
            return "No bill is waiting for your OK in To-Do."
        a.cite("Waiting GST Credit", format_inr(a.ws.pending_review_itc), "Saved bills")
        head = (
            "1 bill is waiting for your OK in To-Do:"
            if len(waiting) == 1
            else f"{len(waiting)} bills are waiting for your OK in To-Do:"
        )
        return "\n".join([head, *capped([f"- {bill_line(bill)}" for bill in waiting])])
    due = ""
    if facts.next_due_date is not None:
        due = f"Next due date: {facts.next_due_title}, {day_label(facts.next_due_date)}."
    a.cite("Waiting in To-Do", f"{len(facts.todo)} waiting", "To-Do")
    if not facts.todo:
        return " ".join(part for part in ("Nothing is waiting in To-Do.", due) if part)
    count = len(facts.todo)
    q = a.question.lower()
    if re.search(r"\bbills?\b", q) and re.search(r"\bapprov\w*|\bwaiting\b|\byour\s+ok\b", q):
        return _bills_waiting(a)
    lines = [
        "1 thing is waiting in To-Do:" if count == 1 else f"{count} things are waiting in To-Do:"
    ]
    if _APPROVAL_RE.search(a.question.lower()):
        to_approve = sum(1 for item in facts.todo if item.bill_id)
        number = str(to_approve) if to_approve else "No"
        noun = "bill is" if to_approve <= 1 else "bills are"
        lines.insert(0, f"{number} {noun} waiting for your OK.")
    elif _FIRST_RE.search(a.question.lower()):
        top = facts.todo[0]
        amount = rupees_text(top.amount_label)
        detail = f": {amount}" if amount else ""
        lines.insert(0, f"Start with this: {top.title.rstrip('.')}{detail}.")
    bills = {bill.bill_id: bill for bill in facts.bills if bill.waiting}
    for item in facts.todo[:_TODO_LINES]:
        amount = rupees_text(item.amount_label)
        lines.append(f"- {item.title}: {amount}" if amount else f"- {item.title}")
        if item.bill_id in bills:
            lines.append(f"  {bill_line(bills[item.bill_id])}")
    if count > _TODO_LINES:
        lines.append(f"and {count - _TODO_LINES} more.")
    if due:
        lines.append(due)
    return "\n".join(lines)


def _bills_waiting(a: Answer) -> str:
    """The bills that wait for an OK, then how much else is in To-Do."""
    todo = a.facts.todo or ()
    bills = {bill.bill_id: bill for bill in a.facts.bills if bill.waiting}
    waiting = [item for item in todo if item.bill_id]
    if not waiting:
        lines = ["No bill is waiting for your OK."]
    else:
        count = plural(len(waiting), "bill is", "bills are")
        lines = [f"{count} waiting for your OK:"]
        lines += capped(
            [
                f"- {bill_line(bills[item.bill_id])}" if item.bill_id in bills else f"- {item.title}"
                for item in waiting
            ]
        )
    others = len(todo) - len(waiting)
    if others:
        things = "other thing is" if others == 1 else "other things are"
        lines.append(f"{others} {things} waiting in To-Do.")
    return "\n".join(lines)


def _order_money(a: Answer, ref: str) -> str:
    """The answer when To-Do has the order among those not paid; "" otherwise."""
    cards = [item for item in a.facts.todo or () if item.code == "PREPAID_UNSETTLED"]
    for card in cards:
        if ref in {order.lstrip("#").upper() for order in card.order_ids}:
            count = plural(card.count, "paid order that has", "paid orders that have")
            return (
                f"No, not yet. Your payment files show no payment for order #{ref}. It is "
                f"among the {count} not reached your bank."
            )
    return ""


def _order(a: Answer) -> str | None:
    match = ORDER_RE.search(a.question.lower())
    if a.facts.todo is None or match is None:
        return None
    ref = (match.group(1) or match.group(2)).upper()
    q = a.question.lower()
    asks_refund = bool(re.search(r"\brefund\w*\b|\breturned?\b", q))
    if _MONEY_RE.search(q) and not asks_refund:
        money = _order_money(a, ref)
        if money:
            return money
    mention = re.compile(rf"#{re.escape(ref)}(?![\w-])", re.IGNORECASE)
    found = [
        item
        for item in a.facts.todo
        if ref in {order.lstrip("#").upper() for order in item.order_ids}
        or mention.search(f"{item.title} {item.reason}")
    ]
    lines: list[str] = []
    if asks_refund or not found:
        refunds = [r for r in a.facts.order_refunds if r.order_id.lstrip("#").upper() == ref]
        for refund in refunds:
            amount = format_inr(refund.amount)
            a.cite(f"Refund of order #{ref}", amount, "Credit notes")
            lines.append(
                f"Order #{ref} was refunded {amount}, counted in {month_label(refund.period)}."
            )
        if asks_refund and not refunds:
            lines.append(f"No refund is saved for order #{ref}.")
    if not found:
        # A card names at most its first 200 orders.
        long_cards = [i for i in a.facts.todo if i.order_ids and i.count > len(i.order_ids)]
        if long_cards:
            lines.append(
                f"Order #{ref} is not among the orders Lemon can search here. It may still belong "
                "to one of these points in To-Do:"
            )
            lines += [f"- {item.title}" for item in long_cards]
        elif not asks_refund:
            lines.append(f"Nothing is open for order #{ref} in To-Do.")
        return "\n".join(lines)
    lines.append(f"Open in To-Do for order #{ref}:")
    lines += [
        # Some cards say their title again as the first words of the reason.
        f"- {rupees_text(item.reason)}"
        if item.reason.startswith(item.title)
        else f"- {item.title}: {rupees_text(item.reason)}"
        for item in found
    ]
    return "\n".join(lines)


def _ca_handover(a: Answer) -> str:
    a.cite("Files for your CA", "Setup, My CA / CS", "Setup")
    return "To give your books to your CA, open Setup, then My CA / CS, and download the file."


def return_status_lines(facts: ChatMonthFacts) -> list[str]:
    """Ready or not, and how many orders are in the return, as Monthly Filing says it."""
    label = month_label(facts.period)
    if facts.return_error:
        return [
            f"Lemon could not work out your {label} return because {facts.return_error}",
            "Open Money & Tax to check.",
        ]
    figures = facts.return_figures
    if figures is None or not figures.has_sales:
        return [
            f"No sales are saved for {label} yet, so its return is not ready.",
            "Upload your Shopify file first.",
        ]
    ready = figures.state == SafeEndState.AUTO_VERIFIED
    first = (
        f"Your {label} return is ready to file."
        if ready
        else f"Your {label} return is not ready yet."
    )
    total, included = figures.orders_total, figures.orders_included
    if total == included:
        second = "Its 1 order is in it." if total == 1 else f"All {total} orders are in it."
    else:
        second = f"{included} of {total} orders are in it."
    return [first, second]


def _filed(a: Answer) -> str:
    lines = ["Lemon cannot see whether you filed it. The GST portal shows it."]
    if a.facts.todo is not None:
        lines += return_status_lines(a.facts)
    return "\n".join(lines)


def _gstin(a: Answer) -> str:
    number = a.ws.brand_profile.brand_gstin.strip()
    if not number:
        return "No GST number is saved yet. Add it in Setup."
    a.cite("GST number", number, "Setup")
    return f"Your GST number is {number}."


def _no_rule(a: Answer) -> str:
    return (
        "Lemon has no ready answer on claiming GST for this. Please check it with your CA "
        "before you claim it."
    )


def _left_out_of_shop(a: Answer, name: str) -> str:
    """Only the invoices of one shop that the return leaves out, and why."""
    market = next((m for m in a.facts.marketplaces if m.name == name), None)
    if market is None:
        return f"No {name} file is saved{a.of_month()}."
    figures = a.facts.return_figures
    reasons = [
        f"- {text}"
        for text in (figures.left_out_reasons if figures is not None else ())
        if name.lower() in text.lower()
    ]
    left = market.invoices_total - market.invoices_included
    if not left and not reasons:
        return f"No {name} invoice is left out of your {a.month()} return."
    verb = "is" if left == 1 else "are"
    head = (
        f"{left} of {market.invoices_total} {name} invoices for {a.month()} {verb} left out of "
        "your return."
    )
    return "\n".join([head, *(reasons or ["Open Money & Tax to see why."])])


def _return_status(a: Answer) -> str:
    a.month_used = True
    shop = MARKETPLACE_RE.search(a.question.lower())
    if shop and re.search(r"\bmissing\b|\bleft\s+out\b|\bnot\s+in\b", a.question.lower()):
        return _left_out_of_shop(a, shop.group(1).title())
    lines = return_status_lines(a.facts)
    figures = a.facts.return_figures
    if figures is None:
        return "\n".join(lines)
    reasons = [f"- {text}" for text in (*figures.left_out_reasons, *figures.open_points)]
    if figures.has_sales and not reasons and figures.state != SafeEndState.AUTO_VERIFIED:
        reasons = ["- Something still needs a check. Open Money & Tax to see it."]
    a.cite("Return", a.label, "Monthly Filing")
    return "\n".join([*lines, *reasons])


def _credit(a: Answer) -> str:
    facts = a.facts
    bills = month_bills(facts)
    credit = facts.credit
    if credit is None:
        if facts.credit_file_unreadable:
            lines = [
                f"Your GST credit file (GSTR-2B){a.of_month()} could not be read. "
                "Upload it once more."
            ]
        else:
            lines = [
                f"Your GST credit file (GSTR-2B){a.of_month()} is not uploaded yet, so Lemon "
                "cannot say how much you can claim."
            ]
        on_bills = sum((bill.gst for bill in bills), ZERO)
        if on_bills > ZERO:
            of_month = f"{a.label} " if a.label else ""
            lines.append(f"The GST on your saved {of_month}bills is {format_inr(on_bills)}.")
            a.cite("GST on saved bills", format_inr(on_bills), "Saved bills")
        return "\n".join(lines)
    total = claimable_credit(credit)
    lines = [a.for_month(f"you can claim {format_inr(total)} GST credit.")]
    a.cite("Safe GSTR-3B Claim", format_inr(total), "GSTR-2B")
    a.cite("Table 4(A)(5)", format_inr(credit.claimable_from_suppliers), "GSTR-2B")
    self_paid = reverse_charge_credit(credit)
    if self_paid > ZERO:
        lines.append(f"- {format_inr(self_paid)} of it is GST you pay yourself and claim back.")
        if credit.claimable_self_paid_imports > ZERO:
            a.cite(
                "Table 4(A)(2), services from abroad",
                format_inr(credit.claimable_self_paid_imports),
                "GSTR-2B",
            )
        if credit.claimable_self_paid_india > ZERO:
            a.cite(
                "Table 4(A)(3), Indian suppliers",
                format_inr(credit.claimable_self_paid_india),
                "GSTR-2B",
            )
    lines += capped([held_line(item) for item in credit.held])
    unnamed = credit.held_total - sum((item.amount for item in credit.held), ZERO)
    if unnamed > ZERO:
        lines.append(unnamed_held_line(unnamed))
    if credit.not_allowed > ZERO:
        lines.append(
            f"- {format_inr(credit.not_allowed)} cannot be claimed (food, personal use or "
            "similar)."
        )
        a.cite("Table 4(B)(1)", format_inr(credit.not_allowed), "GSTR-2B")
    if credit.not_in_books > ZERO:
        lines.append(
            f"- {format_inr(credit.not_in_books)} more is in your GST credit file, but you "
            "have not added that bill."
        )
    return "\n".join(lines)


def _gst_line(a: Answer) -> str:
    amount = gst_on_sales(a.facts)
    if amount is None:
        if a.facts.return_error:
            return f"- Lemon could not work out the GST because {a.facts.return_error}"
        return ""
    a.cite("GST on sales", format_inr(amount), "GSTR-3B Table 3.1(a)")
    return f"- GST on all your sales: {format_inr(amount)}."


def _no_sales(a: Answer) -> str:
    return f"No sales are saved{a.of_month() or ' yet'}."


def _sales(a: Answer, *, count_first: bool = False) -> str:
    facts = a.facts
    if facts.sales is None and not facts.marketplaces:
        return _no_sales(a)
    figures = facts.return_figures
    in_return = figures is not None and figures.has_sales
    orders = ""
    if figures is not None and figures.has_sales:
        orders = f"{figures.orders_included} of {figures.orders_total} orders are in your return."
    elif facts.sales is not None and facts.sales.orders is not None:
        orders = f"Orders: {facts.sales.orders}."
    lines: list[str] = []
    on_sales = gst_on_sales(facts)
    gst_first = False
    if (
        not count_first
        and on_sales is not None
        and GST_ON_SALES_RE.search(a.question.lower())
    ):
        gst_first = True
        amount = format_inr(on_sales)
        lines.append(a.for_month(f"the GST on your sales is {amount}."))
        a.cite("GST on sales", amount, "GSTR-3B Table 3.1(a)")
    if count_first:
        total = figures.orders_total if figures is not None and figures.has_sales else 0
        if not total and facts.sales is not None:
            total = facts.sales.orders or 0
        if in_return and re.search(r"\breturn\b", a.question.lower()):
            lines.append(orders.replace("your return", f"your {a.month()} return"))
            lines.append(f"- You had {plural(total, 'order', 'orders')} that month.")
        else:
            lines.append(f"You had {plural(total, 'order', 'orders')} in {a.month()}.")
            if in_return:
                lines.append(f"- {orders}")
    if facts.sales is not None:
        amount = format_inr(facts.sales.sales_after_returns)
        sentence = f"Shopify sales after returns are {amount} (includes GST)."
        lines.append(f"- {sentence}" if lines else a.for_month(f"your {sentence}"))
        a.cite("Shopify sales after returns", amount, "Shopify file")
        ordered, returned = facts.sales.ordered_total, facts.sales.refunds_total
        if ordered is not None and returned > ZERO:
            lines.append(
                f"- Orders of {format_inr(ordered)}, less {format_inr(returned)} of returns"
                f"{a.of_month('counted in')}."
            )
    for market in facts.marketplaces:
        amount = format_inr(market.sales_incl_gst)
        sentence = f"{market.name} sales after returns are {amount} (includes GST)."
        lines.append(f"- {sentence}" if lines else a.for_month(f"your {sentence}"))
        a.cite(f"{market.name} sales after returns", amount, f"{market.name} file")
    gst = "" if gst_first else _gst_line(a)
    if gst:
        lines.append(gst)
    if orders and not count_first:
        lines.append(f"- {orders}")
    return "\n".join(lines)


def _order_count(a: Answer) -> str:
    return _sales(a, count_first=True)


def _refunds(a: Answer) -> str:
    facts = a.facts
    q = a.question.lower()
    refunds = facts.refunds
    shops = sorted({name.title() for name in MARKETPLACE_RE.findall(q)})
    if shops:
        refunds = tuple(refund for refund in refunds if refund.marketplace in shops)
    total = sum((refund.amount for refund in refunds), ZERO)
    if facts.todo is None and facts.sales is not None and not shops:
        total = facts.sales.refunds_total
    if total == ZERO and not refunds:
        if shops:
            return f"No {' or '.join(shops)} return is saved{a.of_month()}."
        if facts.sales is None and not facts.marketplaces:
            return _no_sales(a)
        return f"No refund is saved{a.of_month()}."
    a.cite("Refunds and returned orders", format_inr(total), "Credit notes")
    if shops:
        head = f"{' and '.join(shops)} returns in {a.month()}: {format_inr(total)}."
    elif refunds and re.search(r"\bhow\s+many\b|\bnumber\s+of\b", q):
        count = plural(len(refunds), "refund or returned order", "refunds and returned orders")
        head = f"You had {count} in {a.month()}, {format_inr(total)} in all."
    elif refunds and re.search(r"\bcustomers?\b|\bwho\b", q):
        head = (
            f"These orders were returned or refunded in {a.month()}, {format_inr(total)} in "
            "all. Lemon shows order numbers, not names."
        )
    else:
        head = a.for_month(f"you refunded {format_inr(total)}.")
    lines = [head]
    lines += capped(
        [
            f"- {refund.marketplace + ' return' if refund.marketplace else 'Order'} "
            f"{refund.order_id}: {format_inr(refund.amount)}"
            for refund in refunds
        ]
    )
    estimated = sum(1 for refund in refunds if refund.date_is_estimated)
    if estimated == 1:
        lines.append(f"Lemon does not know the exact day of 1 refund, so it is counted in {a.label}.")
    elif estimated:
        lines.append(
            f"Lemon does not know the exact day of {estimated} of these refunds, so they are "
            f"counted in {a.label}."
        )
    return "\n".join(lines)


def _courier(a: Answer) -> str:
    facts = a.facts
    q = a.question.lower()
    weight = facts.sales.weight_dispute if facts.sales is not None else ZERO
    lines: list[str] = []
    if re.search(r"\bcod\b|\bcash\b", q) or not WEIGHT_RE.search(q):
        months = facts.cod_by_month
        if facts.todo is None:
            total = facts.sales.cod_pending if facts.sales is not None else ZERO
        else:
            total = sum((month.amount for month in months), ZERO)
        asked = facts.named_period if facts.todo is not None else ""
        in_month = sum((month.amount for month in months if month.period == asked), ZERO)
        if asked and in_month != total:
            of_asked = f"from {a.month()}"
            if in_month > ZERO:
                a.cite("Pending COD Cash", format_inr(in_month), "Shiprocket")
                lines.append(
                    f"Shiprocket still has {format_inr(in_month)} of your cash on delivery "
                    f"money {of_asked}."
                )
            else:
                lines.append(
                    f"No cash on delivery money {of_asked} is waiting with Shiprocket."
                )
            lines.append(f"- In all months together it is {format_inr(total)}.")
        elif total > ZERO:
            a.cite("Pending COD Cash", format_inr(total), "Shiprocket")
            lines.append(
                f"Shiprocket still has {format_inr(total)} of your cash on delivery money."
            )
            lines += [
                f"- {month_label(month.period)}: {format_inr(month.amount)}"
                for month in facts.cod_by_month
            ]
        else:
            lines.append("No cash on delivery money is waiting with Shiprocket.")
    if weight > ZERO:
        a.cite("Weight Dispute", format_inr(weight), "Shiprocket")
        lines.append(f"- Courier weight charges to dispute{a.of_month()}: {format_inr(weight)}.")
    elif not lines:
        lines.append(f"No courier weight charge needs a dispute{a.of_month()}.")
    return "\n".join(lines)


def _bank(a: Answer) -> str:
    facts = a.facts
    lines: list[str] = []
    if facts.sales is None:
        lines.append(f"No Shopify payment file is saved{a.of_month()}.")
    else:
        received = format_inr(facts.sales.bank_received)
        sentence = f"{received} reached your bank, going by your payment files."
        label = a.month()
        lines.append(f"For {label}, {sentence}" if label else sentence)
        a.cite("Bank Received", received, "Payment files")
        net = facts.sales.razorpay_net
        if net is not None and net > ZERO and net != facts.sales.bank_received:
            lines.append(f"- Razorpay payments after fees: {format_inr(net)}.")
            a.cite("Razorpay Prepaid Net", format_inr(net), "Razorpay")
    for market in facts.marketplaces:
        if market.payout is not None:
            lines.append(f"- {market.name} paid you {format_inr(market.payout)}.")
    return "\n".join(lines)


_NOTHING_UNPAID = "No paid order is waiting to reach your bank, going by the files you added."


def _unpaid(a: Answer) -> str:
    facts = a.facts
    if facts.todo is None:
        sales = a.ws.latest_sales_recon
        waiting = [
            e for e in (sales.exceptions if sales else ()) if e.code == "PREPAID_UNSETTLED"
        ]
        if not waiting:
            return _NOTHING_UNPAID
        total = format_inr(sum((abs(e.amount_diff) for e in waiting), ZERO))
        return (
            f"{plural(len(waiting), 'paid order has', 'paid orders have')} not reached your "
            f"bank yet: {total}."
        )
    cards = [item for item in facts.todo if item.code == "PREPAID_UNSETTLED"]
    if not cards:
        return _NOTHING_UNPAID
    lines: list[str] = []
    for card in cards:
        amount = format_inr(card.amount or ZERO)
        lines.append(f"{card.title}: {amount}.")
        a.cite("Not received yet", amount, "To-Do")
        if card.order_ids:
            shown = ", ".join(card.order_ids[:LIST_LINES])
            more = card.count - min(len(card.order_ids), LIST_LINES)
            lines.append(f"- Orders: {shown}" + (f" and {more} more" if more > 0 else ""))
        lines.append(rupees_text(card.reason))
    return "\n".join(lines)


def _marketplace(a: Answer) -> str:
    q = a.question.lower()
    wanted = sorted({name.title() for name in MARKETPLACE_RE.findall(q)})
    asks_payout = bool(
        re.search(r"\b(pay|paid|owes?|payout\w*|settle\w*|money|bank|received)\b", q)
    )
    asks_gst = bool(re.search(r"\b(?:gst|tax)\b", q)) and not asks_payout
    blocks: list[str] = []
    for name in wanted:
        market: ChatMarketplaceFigures | None = next(
            (m for m in a.facts.marketplaces if m.name == name), None
        )
        if market is None:
            blocks.append(f"No {name} file is saved{a.of_month()}.")
            continue
        sales = format_inr(market.sales_incl_gst)
        a.cite(f"{name} sales after returns", sales, f"{name} file")
        payout = "" if market.payout is None else format_inr(market.payout)
        if payout:
            a.cite(f"{name} payout", payout, f"{name} payment file")
        lines: list[str] = []
        if asks_gst:
            lines.append("Lemon does not split GST by shop here.")
            on_sales = gst_on_sales(a.facts)
            if on_sales is not None:
                lines[0] += f" GST on all your {a.month()} sales is {format_inr(on_sales)}."
                a.cite("GST on sales", format_inr(on_sales), "GSTR-3B Table 3.1(a)")
            lines.append(f"- {name} sales after returns: {sales} (includes GST).")
        elif asks_payout:
            if payout:
                lines.append(a.for_month(f"{name} paid you {payout}."))
            else:
                lines.append(
                    f"Your saved {name} files{a.of_month()} do not show what {name} paid you. "
                    f"Add the {name} payment file to see it."
                )
            lines.append(f"- {name} sales after returns: {sales} (includes GST).")
        else:
            lines.append(a.for_month(f"your {name} sales after returns are {sales} (includes GST)."))
            if payout:
                lines.append(f"- {name} paid you {payout}.")
        if market.invoices_total:
            lines.append(
                f"- {market.invoices_included} of {market.invoices_total} invoices are in your "
                "return."
            )
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _gst_to_pay(a: Answer) -> str:
    """For a question the amount-to-pay answer of the API did not take."""
    facts = a.facts
    figures = facts.return_figures
    if figures is not None and figures.has_sales:
        amount = format_inr(figures.gst_to_pay)
        a.cite("GST to pay", amount, "GSTR-3B")
        head = a.for_month(f"you need to pay {amount} GST.")
        return "\n".join([head, _gst_line(a), *gst_split_lines(figures, a.question)])
    if facts.return_error:
        return f"Lemon could not work out the GST{a.of_month()} because {facts.return_error}"
    on_sales = facts.sales_gst_payable
    lines: list[str] = []
    if on_sales is None:
        lines.append(
            f"Lemon cannot say the GST to pay{a.of_month()} here. Open Money & Tax to see it."
        )
    else:
        label = a.month()
        of_month = f"{label} " if label else ""
        lines.append(f"GST on your {of_month}sales is {format_inr(on_sales)}.")
        a.cite("GST on sales", format_inr(on_sales), "Sales file")
    if facts.credit is not None:
        credit = format_inr(claimable_credit(facts.credit))
        lines.append(f"GST credit you can claim: {credit}.")
        a.cite("Safe GSTR-3B Claim", credit, "GSTR-2B")
    return "\n".join(lines)


def _gateway_fees(a: Answer) -> str:
    sales = a.facts.sales
    if sales is None or not (sales.gateway_fees or sales.gateway_gst):
        lines = [f"No Razorpay fee is saved{a.of_month()}."]
        lines += _saved_bill_lines(a, {"razorpay"})
        return "\n".join(lines)
    fees, gst = format_inr(sales.gateway_fees), format_inr(sales.gateway_gst)
    a.cite("Razorpay fees before GST", fees, "Payment file")
    a.cite("GST on Razorpay fees", gst, "Payment file")
    head = a.for_month(f"Razorpay's fees are {fees} before GST.") if a.label else (
        f"Razorpay's fees are {fees} before GST."
    )
    return f"{head}\n- GST on those fees: {gst}."


def _market_bills(a: Answer) -> str:
    """The saved bills of the shop named: its fees can be on them."""
    shops = sorted({name.title() for name in MARKETPLACE_RE.findall(a.question.lower())})
    lines = _saved_bill_lines(a, {name.lower() for name in shops})
    return "\n".join(lines) or f"No bill from {' or '.join(shops)} is saved."


def _saved_bill_lines(a: Answer, names: set[str]) -> list[str]:
    """One line per saved bill of a company with one of these words in its name."""
    lines = [
        f"- Saved bill from {bill.vendor_name}"
        + (f", {month_label(bill.return_period)}" if bill.return_period else "")
        + f": {format_inr(bill.total_amount)} (includes GST)."
        for bill in a.facts.bills
        if names.intersection(words_of(bill.vendor_name))
    ]
    return capped(lines)


def _uploaded(a: Answer) -> str:
    facts = a.facts
    if facts.todo is None:
        return "Open Money & Tax to see which months you have added."
    q = a.question.lower()
    month = next((m for m in facts.months if m.period == facts.period), None)
    if facts.named_period:
        checks = (
            (r"shopify", "Shopify file", month is not None and month.shopify_sales is not None),
            (r"amazon", "Amazon file", month is not None and "Amazon" in month.marketplaces),
            (r"flipkart", "Flipkart file", month is not None and "Flipkart" in month.marketplaces),
            (
                r"2b|credit\s+file",
                "GST credit file (GSTR-2B)",
                month is not None and month.has_credit_file,
            ),
            (r"\bbills?\b", "bill", month is not None and month.has_bills),
        )
        for pattern, what, saved in checks:
            if re.search(pattern, q):
                if saved:
                    return f"Yes. Your {what} for {a.month()} is saved."
                return f"No. No {what} is saved for {a.month()}."
    if not facts.months:
        return "Nothing is uploaded yet."
    lines: list[str] = []
    for item in facts.months:
        kinds = ["Shopify file"] if item.shopify_sales is not None else []
        kinds += [f"{name} file" for name in item.marketplaces]
        if item.has_bills:
            kinds.append("bills")
        if item.has_credit_file:
            kinds.append("GST credit file")
        lines.append(f"- {month_label(item.period)}: {', '.join(kinds)}")
    return "\n".join(["Saved so far:", *capped(lines, 12)])


def _ledger(a: Answer) -> str:
    total = format_inr(sum((posting.dr for posting in a.ws.trial_balance), ZERO))
    a.cite("Books Balanced", f"{total} Dr==Cr", "Books")
    a.cite("Booked Bills", f"{a.ws.auto_verified_bills_count} of {a.ws.total_bills}", "Saved bills")
    return (
        f"Your saved purchase books are 100% balanced ({total} on both sides) across "
        f"{a.ws.auto_verified_bills_count} booked bills, counting every month. Your CA can "
        "download the Tally file (sales and bills) and the GSTR-3B file: open Money & Tax, "
        "Monthly Filing."
    )


_SALES_WORD_RE = re.compile(r"\b(?:sales?|sell|sells|selling|sold|revenue|turnover|bikri)\b")
_GST_AMOUNT_RE = re.compile(r"\bhow\s+much\s+(?:gst|tax)\b")


def _month_sales(month: ChatMonthSummary) -> Decimal | None:
    if month.shopify_sales is None and month.marketplace_sales is None:
        return None
    return (month.shopify_sales or ZERO) + (month.marketplace_sales or ZERO)


def _month_value(a: Answer, month: ChatMonthSummary, measure: str) -> Decimal | None:
    if measure == "gst":
        return month.gst_on_sales
    if measure == "credit":
        return month.credit
    if measure == "spend":
        bills = tuple(b for b in a.facts.bills if b.return_period == month.period)
        return bills_total(bills) if bills else None
    return _month_sales(month)


def _month_line(a: Answer, month: ChatMonthSummary, measure: str, with_sales: bool) -> str:
    value = _month_value(a, month, measure)
    label = month_label(month.period)
    if value is None:
        missing = {"credit": "GST credit file not uploaded", "spend": "no bills saved"}
        return f"- {label}: {missing.get(measure, 'no sales saved')}"
    if measure == "gst":
        parts = [f"GST on sales {format_inr(value)}"]
        if month.gst_to_pay is not None:
            parts.append(f"to pay {format_inr(month.gst_to_pay)}")
        sales = _month_sales(month)
        if with_sales and sales is not None:
            parts.insert(0, f"sales {format_inr(sales)}")
        return f"- {label}: {', '.join(parts)}"
    if measure == "sales" and month.marketplace_sales is not None and month.marketplaces:
        names = " and ".join(month.marketplaces)
        market = format_inr(month.marketplace_sales)
        return f"- {label}: {format_inr(value)} ({names} {market} of it)"
    return f"- {label}: {format_inr(value)}"


def _measure_asked(question: str) -> str:
    if re.search(r"\b(?:credit|itc)\b", question):
        return "credit"
    if re.search(r"\b(?:spen[dt]\w*|expenses?|bills?|purchases?)\b", question):
        return "spend"
    return "gst" if re.search(r"\b(?:gst|tax)\b", question) else "sales"


_NOTHING_SAVED = {"spend": "No bills are", "credit": "No GST credit file is"}


def _period_head(
    measure: str, label: str, found: list[tuple[Decimal, ChatMonthSummary]], all_saved: bool
) -> str:
    """The total first, with the name of the period."""
    total = format_inr(sum((value for value, _ in found), ZERO))
    saved = "" if all_saved else "saved "
    if measure == "sales":
        return f"From {label} your {saved}sales after returns are {total} (includes GST)."
    if measure == "spend":
        return f"From {label} your saved bills add up to {total} (includes GST)."
    if measure == "credit":
        return f"From {label} you can claim {total} GST credit, going by the saved files."
    head = f"From {label} the GST on your {saved}sales is {total}"
    to_pay = [month.gst_to_pay for _, month in found if month.gst_to_pay is not None]
    if len(to_pay) < len(found):
        return f"{head}."
    return f"{head} and the GST to pay is {format_inr(sum(to_pay, ZERO))}."


def _by_period(a: Answer, periods: tuple[str, ...], measure: str) -> str:
    """A range, a quarter, the last N months or a year: its name, the total, then each month."""
    facts = a.facts
    saved = {month.period: month for month in facts.months}
    label = period_label(periods)
    paid = [CANNOT_SEE_PAYMENT] if PAID_RE.search(a.question.lower()) else []
    months = [saved.get(period, ChatMonthSummary(period=period)) for period in periods]
    found = [
        (value, month)
        for month in months
        if (value := _month_value(a, month, measure)) is not None
    ]
    if not found:
        nothing = _NOTHING_SAVED.get(measure, "No sales are")
        lines = [*paid, f"{nothing} saved for {label}."]
        newest = [
            _month_line(a, month, measure, False)
            for month in facts.months
            if _month_value(a, month, measure) is not None
        ][:3]
        return "\n".join([*lines, "Saved so far:", *newest] if newest else lines)
    current = default_return_period(facts.today)
    listed = [
        month
        for month in months
        if (month.period[2:], month.period[:2]) <= (current[2:], current[:2])
    ]
    # A year starts at its first month that has something.
    while len(periods) == 12 and listed and _month_value(a, listed[0], measure) is None:
        listed = listed[1:]
    for value, month in found:
        a.cite(month_label(month.period), format_inr(value), "Saved files")
    head = _period_head(measure, label, found, len(found) == len(listed) == len(periods))
    lines = [_month_line(a, month, measure, False) for month in listed]
    return "\n".join([*paid, head, *lines])


def _by_month(a: Answer) -> str:
    """One line for each month asked: several named, a calendar year, or every saved month."""
    facts = a.facts
    if facts.todo is None:
        return _sales(a)
    q = a.question.lower()
    kind, values = months_asked(q, today=facts.today)
    if kind == "period":
        return _by_period(a, values, _measure_asked(q))
    measure = "sales" if kind in ("best", "worst") else _measure_asked(q)
    with_sales = bool(_SALES_WORD_RE.search(q)) and not _GST_AMOUNT_RE.search(q)
    saved = {month.period: month for month in facts.months}
    if kind == "months":
        periods = list(values)
    else:
        periods = [
            month.period
            for month in reversed(facts.months)
            if _month_value(a, month, measure) is not None
            and (kind != "year" or month.period.endswith(values[0]))
        ]
    months = [saved.get(period, ChatMonthSummary(period=period)) for period in periods]
    found = [
        (value, month)
        for month in months
        if (value := _month_value(a, month, measure)) is not None
    ]
    if not found and kind != "months":
        when = f" for {values[0]}" if kind == "year" else " yet"
        return f"{_NOTHING_SAVED.get(measure, 'No sales are')} saved{when}."
    total = format_inr(sum((value for value, _ in found), ZERO))
    if kind in ("best", "worst"):
        pick = max if kind == "best" else min
        value, month = pick(found, key=lambda row: row[0])
        word = "best" if kind == "best" else "lowest"
        head = (
            f"Your {word} month is {month_label(month.period)} with {format_inr(value)} "
            "(includes GST)."
        )
    elif kind == "year":
        year = values[0]
        head = {
            "sales": f"In {year} your saved sales are {total} (includes GST).",
            "gst": f"In {year} the GST on your saved sales is {total}.",
            "spend": f"In {year} your saved bills add up to {total} (includes GST).",
            "credit": f"In {year} you can claim {total} GST credit, going by the saved files.",
        }[measure]
        a.cite(f"Total for {year}", total, "Saved files")
    else:
        head = {
            "sales": "Your sales after returns, month by month (includes GST):",
            "gst": "Your GST, month by month:",
            "spend": "Your saved bills, month by month (includes GST):",
            "credit": "GST credit you can claim, month by month:",
        }[measure]
    for value, month in found:
        a.cite(month_label(month.period), format_inr(value), "Saved files")
    return "\n".join([head, *[_month_line(a, m, measure, with_sales) for m in months]])


_WRITERS: dict[str, Callable[[Answer], str | None]] = {
    **BILL_WRITERS,
    "bank": _bank,
    "by_month": _by_month,
    "ca_handover": _ca_handover,
    "courier": _courier,
    "credit": _credit,
    "filed": _filed,
    "gateway_fees": _gateway_fees,
    "gst_to_pay": _gst_to_pay,
    "gstin": _gstin,
    "ledger": _ledger,
    "market_bills": _market_bills,
    "marketplace": _marketplace,
    "no_rule": _no_rule,
    "order": _order,
    "order_count": _order_count,
    "refunds": _refunds,
    "return_status": _return_status,
    "sales": _sales,
    "todo": _todo,
    "unpaid": _unpaid,
    "uploaded": _uploaded,
}


def _dash_line(text: str) -> str:
    return f"- {text[:1].upper()}{text[1:]}"


def _summary(a: Answer) -> str:
    """No rule matched: show what the books hold for the month."""
    facts = a.facts
    lines = [f"{BOOKS_SUMMARY_START} for {facts.brand_name}:"]
    label = a.month()
    of_month = f"{label} " if label else ""
    if facts.sales is not None or facts.marketplaces:
        total = format_inr(sales_total(facts))
        line = f"{of_month}sales after returns: {total} (GST included)."
        a.cite("Total Sales (incl. GST)", total, "Sales files")
        gst = gst_on_sales(facts)
        if gst is not None:
            line += f" GST on these sales: {format_inr(gst)}."
            a.cite("GST on sales", format_inr(gst), "Sales files")
        lines.append(_dash_line(line))
    if facts.sales is not None:
        line = f"{of_month}money in your bank: {format_inr(facts.sales.bank_received)}."
        if facts.sales.cod_pending > ZERO:
            line += (
                " Still with the courier (cash on delivery): "
                f"{format_inr(facts.sales.cod_pending)}."
            )
        lines.append(_dash_line(line))
    bills = month_bills(facts)
    waiting = sum(1 for bill in bills if bill.waiting)
    lines.append(_dash_line(f"{of_month}bills: {len(bills)} saved, {waiting} waiting for your OK."))
    if facts.credit is not None:
        claim = format_inr(claimable_credit(facts.credit))
        line = f"- GST credit you can claim: {claim}."
        if facts.credit.held_total > ZERO:
            line += (
                f" Not counted yet: {format_inr(facts.credit.held_total)}. Ask \"Why is my GST "
                "credit held?\" for the reasons."
            )
        lines.append(line)
        a.cite("Safe GSTR-3B Claim", claim, "GSTR-2B")
    if facts.todo is not None:
        lines.append(f"- To-Do: {len(facts.todo)} waiting, across all months.")
    return "\n".join(lines)


def _first_sentences(a: Answer, topics: tuple[str, ...]) -> list[str]:
    """What has to be said before the figures, when they are not quite what was asked."""
    lines: list[str] = []
    missing = not_worked_out(a.question)[0]
    if missing:
        lines.append(f"Lemon does not work out your {missing}.")
    today = a.facts.today
    if DAY_TOPICS.intersection(topics) and single_day_period(a.question, today=today):
        lines.append("Lemon adds up whole months, not single days.")
    elif (
        a.month_used
        and not a.facts.month_note
        and "by_month" not in topics
        and period_months(a.question, today=today)
    ):
        lines.append("Lemon shows this one month at a time.")
    return lines


def answer_from_books(
    question: str,
    facts: ChatMonthFacts,
    ws: WorkspaceStateResponse,
    routed_intent: str | None = None,
) -> BooksAnswer:
    """The answer for every topic of the question, or a summary of the books."""
    answer = Answer(facts=facts, ws=ws, question=as_one_person(question), cites=[])
    topics = question_topics(
        question,
        routed_intent,
        tuple(bill.vendor_name for bill in facts.bills),
        today=facts.today,
    )
    sections = [text for topic in topics if (text := _WRITERS[topic](answer))]
    if not sections:
        sections = [_summary(answer)]
    text = "\n\n".join(sections)
    if facts.month_note and answer.month_used:
        text = f"{facts.month_note}\n{text}"
    text = "\n".join([*_first_sentences(answer, topics), text])
    cites = tuple({(c.label, c.value, c.source): c for c in answer.cites}.values())
    return BooksAnswer(text=text, citations=cites)
