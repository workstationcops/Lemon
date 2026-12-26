"""To-Do cards for open sales and marketplace problems: one card per month and kind of problem.

Pure functions over saved results: no database, no AI, exact Decimal only. Texts are for a
founder. Codes stay in ``ca_technical_details``.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from src.engine.gst import _q, format_inr, validate_gstin, validate_hsn_digits
from src.engine.reconcile_sales import affects_gst_return
from src.schema import (
    FounderInboxCategory,
    FounderInboxItem,
    FounderInboxUrgency,
    GSPOutwardSupplyLine,
    ReconciliationException,
    SafeEndState,
    WorkspaceSalesMonth,
)

ZERO = Decimal("0.00")
MAX_ORDER_IDS = 200
MAX_CA_ORDER_IDS = 20
NOT_YOUR_GST = "This does not change your GST."
WRONG_CUSTOMER_GSTIN = "INVALID_BUYER_GSTIN_TREATED_B2CS"
MISSING_TAX_CODE = "HSN_CODE_MISSING"
# These totals already have their own card with the full amount.
_OWN_CARD_CODES = frozenset({"COD_REMITTANCE_PENDING", "SHIPROCKET_WEIGHT_DISCREPANCY"})
# Settings in Shopify that change the GST, although the return itself is complete.
_SHOP_SETTING_CODES = frozenset({"OLD_GST_RATE_CHARGED", "SHIPPING_WITHOUT_GST"})
_REGISTERED_KINDS = frozenset({"b2b", "cdnr_credit_note", "cdnr_debit_note"})
_CHANNEL_NAMES = {"amazon_in": "Amazon", "flipkart": "Flipkart"}


MONTH_NAMES = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def month_label(period: str) -> str:
    """'122026' -> 'December 2026'; anything that is not a month comes back unchanged."""
    cleaned = period.strip()
    if len(cleaned) == 6 and cleaned.isdigit() and 1 <= int(cleaned[:2]) <= 12:
        return f"{MONTH_NAMES[int(cleaned[:2]) - 1]} {int(cleaned[2:])}"
    return cleaned


def month_range_label(periods: Sequence[str]) -> str:
    """'December 2026', 'October to December 2026' or 'November 2026 to January 2027'."""
    ordered = sorted(periods, key=lambda period: (period[2:], period[:2]))
    first, last = ordered[0], ordered[-1]
    if first == last:
        return month_label(last)
    start = month_label(first)
    if first[2:] == last[2:]:
        start = start.split(" ")[0]
    return f"{start} to {month_label(last)}"


@dataclass(frozen=True)
class _Problem:
    """Texts of one kind of problem and what To-Do offers for it."""

    one: str
    many: str
    why: str = ""
    group: str = ""
    fix: str = ""
    action: str = "review_cod"
    button: str = "Open this month"
    code: str = ""  # The saved code, when the key of this table is not it.
    ca_note: str = ""


# A TAX_RATE_MISMATCH with too little GST has its own card and its own answer. The card
# under the saved code is for too much GST.
_TOO_LITTLE_GST = "TAX_RATE_MISMATCH:UNDER_COLLECTED"


# The order of this table is the order of the cards.
_PROBLEMS: dict[str, _Problem] = {
    "MISSING_BUYER_STATE": _Problem(
        "Order {ref} has no delivery state",
        "{count} orders have no delivery state",
        "Without the state, Lemon cannot tell which GST applies. Choose the state for each order.",
        "state", "buyer_state", "fix_orders", "Choose the state",
    ),
    WRONG_CUSTOMER_GSTIN: _Problem(
        "Order {ref} has a wrong customer GST number",
        "{count} orders have a wrong customer GST number",
        "The GST number is not valid, so the sale is filed as a sale to a normal customer. "
        "Correct the number, or say that the customer has none.",
        "customer_gstin", "buyer_gstin", "fix_orders", "Correct the number",
    ),
    "EXPORT_ORDER_NEEDS_CHOICE": _Problem(
        "Order {ref} went outside India",
        "{count} orders went outside India",
        "Lemon cannot tell if you exported with or without paying GST. Choose it for each order.",
        "export", "export_choice", "fix_orders", "Choose with or without GST",
    ),
    "ZERO_TAX_ON_TAXABLE_GOODS": _Problem(
        "Order {ref} was sold without GST",
        "{count} orders were sold without GST",
        "Say if these products are really tax-free. If not, GST is due on them.",
        "zero_gst", "zero_gst", "fix_orders", "Check these orders",
    ),
    "MIXED_RATE_REFUND_SPLIT": _Problem(
        "Order {ref} has a refund with different GST rates",
        "{count} refunds belong to orders with different GST rates",
        "Say what came back in each order, so the right GST is taken back.",
        "refund_item", "refund_item", "fix_orders", "Say what came back",
    ),
    MISSING_TAX_CODE: _Problem(
        "Order {ref} has a product without a tax code",
        "{count} orders have products without a tax code",
        "The return needs a tax code (HSN) for these products. You add it once per product.",
        "tax_codes", action="add_tax_codes", button="Add tax codes",
    ),
    "ILLEGAL_GST_RATE_SLAB": _Problem(
        "The GST of order {ref} fits no GST rate",
        "The GST of {count} orders fits no GST rate",
        "They are not in the return. If an order has products with different rates, add their "
        "tax codes. Otherwise check the GST of the order in Shopify.",
        action="add_tax_codes", button="Add tax codes",
    ),
    _TOO_LITTLE_GST: _Problem(
        "Order {ref} was charged too little GST",
        "{count} orders were charged too little GST",
        "These products were charged less GST than their rate. Say if the missing GST is due.",
        "gst_too_low", "gst_too_low", "fix_orders", "Check these orders",
        code="TAX_RATE_MISMATCH",
    ),
    "TAX_RATE_MISMATCH": _Problem(
        "Order {ref} was charged too much GST",
        "{count} orders were charged too much GST",
        "Your return shows the GST you charged, and you must pay all of it. Is the tax code "
        "right? Then confirm it here.",
        "gst_too_high", "gst_too_high", "fix_orders", "Check these orders",
        ca_note="CGST Act Sec 76: tax collected must be paid.",
    ),
    "INVALID_SELLER_STATE": _Problem(
        "Your business state is wrong on order {ref}",
        "Your business state is wrong on {count} orders",
    ),
    "INVALID_ORDER_DATE": _Problem(
        "Order {ref} has no valid date", "{count} orders have no valid date"
    ),
    "DUPLICATE_SHOPIFY_ORDER": _Problem(
        "Shopify order {ref} appears twice", "{count} Shopify orders appear twice"
    ),
    "NON_INR_ORDER": _Problem(
        "Order {ref} is in a foreign currency", "{count} orders are in a foreign currency"
    ),
    "INVALID_ORDER_AMOUNTS": _Problem(
        "Order {ref} has broken totals", "{count} orders have broken totals"
    ),
    "ORDER_MATH_DRIFT": _Problem(
        "The amounts of order {ref} do not add up", "The amounts of {count} orders do not add up"
    ),
    "EXPORT_TAX_CHARGED": _Problem(
        "Export order {ref} was charged GST", "{count} export orders were charged GST"
    ),
    "EXPORT_TAX_MISSING": _Problem(
        "Export order {ref} has no GST", "{count} export orders have no GST"
    ),
    "INVALID_PARTIAL_COD_SPLIT": _Problem(
        "The cash-on-delivery part of order {ref} is wrong",
        "The cash-on-delivery part of {count} orders is wrong",
    ),
    "INVALID_PARTIAL_REFUND_AMOUNT": _Problem(
        "The refund of order {ref} is higher than the order",
        "{count} refunds are higher than the order",
    ),
    "PARTIAL_REFUND_AMOUNT_UNKNOWN": _Problem(
        "Order {ref} was partly refunded, but the amount is missing",
        "{count} orders were partly refunded, but the amounts are missing",
    ),
    "REFUND_WITHOUT_CREDIT_NOTE": _Problem(
        "The refund of order {ref} has no credit note", "{count} refunds have no credit note"
    ),
    "REFUND_AMOUNT_MISMATCH": _Problem(
        "The refund of order {ref} differs from its credit note",
        "{count} refunds differ from their credit notes",
    ),
    "CANCELLED_ORDER_HAS_SETTLEMENT": _Problem(
        "Cancelled order {ref} still has a payment", "{count} cancelled orders still have payments"
    ),
    "SHIPPING_WITHOUT_GST": _Problem(
        "Shopify charged no GST on the shipping of order {ref}",
        "Shopify charged no GST on shipping in {count} orders",
        "GST is due on shipping too, so it is added to your return. Turn on tax on shipping in "
        "Shopify, so that your customers pay it.",
    ),
    "OLD_GST_RATE_CHARGED": _Problem(
        "Order {ref} was charged an old GST rate",
        "{count} orders were charged an old GST rate",
        "For most goods, 12% and 28% ended on 22 September 2025. Check the tax settings in "
        "Shopify.",
    ),
    "PREPAID_UNSETTLED": _Problem(
        "Order {ref} has not reached your bank yet",
        "{count} paid orders have not reached your bank yet",
        "The payment files do not show these payments yet. Add the newest Razorpay file.",
        "payouts",
    ),
    "PREPAID_RTO_REFUND_PENDING": _Problem(
        "The refund of order {ref} is not in your payment file yet",
        "{count} refunds are not in your payment file yet",
    ),
    "ORDER_MISSING_SHIPMENT": _Problem(
        "Order {ref} has no courier record", "{count} orders have no courier record"
    ),
    "RTO_IN_TRANSIT_PENDING_RECEIPT": _Problem(
        "The return of order {ref} is still on the way", "{count} returns are still on the way"
    ),
    "SHIPMENT_LOST_CLAIM_REQUIRED": _Problem(
        "The parcel of order {ref} is lost: raise a claim",
        "{count} parcels are lost: raise a claim",
    ),
    "CANCELLED_ORDER_HAS_COURIER_CHARGES": _Problem(
        "Cancelled order {ref} still has courier charges",
        "{count} cancelled orders still have courier charges",
    ),
    "PARTIAL_COD_SPLIT_UNKNOWN": _Problem(
        "The cash-on-delivery part of order {ref} is unknown",
        "The cash-on-delivery part of {count} orders is unknown",
    ),
    "UNEXPECTED_COD_REMITTANCE": _Problem(
        "Order {ref} has a cash-on-delivery payout it should not have",
        "{count} orders have a cash-on-delivery payout they should not have",
    ),
    "COD_MISSING_UTR": _Problem(
        "The cash-on-delivery payout of order {ref} has no bank reference",
        "{count} cash-on-delivery payouts have no bank reference",
    ),
    "COD_ORDER_HAS_RAZORPAY_PAYMENT": _Problem(
        "Cash-on-delivery order {ref} also has an online payment",
        "{count} cash-on-delivery orders also have an online payment",
    ),
    "COD_OVER_REMITTANCE": _Problem(
        "The cash-on-delivery payout of order {ref} is too high",
        "{count} cash-on-delivery payouts are too high",
    ),
    "COD_SHORT_REMITTANCE": _Problem(
        "The cash-on-delivery payout of order {ref} is too low",
        "{count} cash-on-delivery payouts are too low",
    ),
    "RAZORPAY_AMOUNT_MISMATCH": _Problem(
        "The payment of order {ref} differs from the sale",
        "{count} payments differ from the sale",
    ),
    "RAZORPAY_MISSING_UTR": _Problem(
        "The payment of order {ref} has no bank reference",
        "{count} payments have no bank reference",
    ),
    "RAZORPAY_REFUND_MISSING_UTR": _Problem(
        "The refund of order {ref} has no bank reference",
        "{count} refunds have no bank reference",
    ),
    "RAZORPAY_REFUND_MATH_ERROR": _Problem(
        "The amounts of refund {ref} do not add up", "The amounts of {count} refunds do not add up"
    ),
    "RAZORPAY_SETTLEMENT_MATH_ERROR": _Problem(
        "The amounts of payout {ref} do not add up", "The amounts of {count} payouts do not add up"
    ),
    "RAZORPAY_UNHANDLED_TX_TYPE": _Problem(
        "Payment entry {ref} needs a check", "{count} payment entries need a check"
    ),
    "UNMATCHED_RAZORPAY_SETTLEMENT": _Problem(
        "Payment {ref} belongs to no order", "{count} payments belong to no order"
    ),
    "PAYMENT_MATCHES_SEVERAL_ORDERS": _Problem(
        "Payment {ref} fits more than one order", "{count} payments fit more than one order"
    ),
    "UNMATCHED_SHIPROCKET_SHIPMENT": _Problem(
        "Parcel {ref} belongs to no order", "{count} parcels belong to no order"
    ),
    "DUPLICATE_RAZORPAY_ENTITY": _Problem(
        "Payment {ref} appears twice", "{count} payments appear twice"
    ),
    "DUPLICATE_SHIPROCKET_AWB": _Problem(
        "Parcel {ref} appears twice", "{count} parcels appear twice"
    ),
    "DUPLICATE_SHIPROCKET_ORDER": _Problem(
        "Order {ref} has two parcels", "{count} orders have two parcels"
    ),
    "CROSS_SOURCE_UTR_COLLISION": _Problem(
        "The bank reference of {ref} is used twice", "{count} bank references are used twice"
    ),
    "UTR_DATE_MISMATCH": _Problem(
        "The bank reference of {ref} has another date", "{count} bank references have another date"
    ),
    "EXTERNAL_INVOICE_NO_TRUNCATED": _Problem(
        "Invoice number on {ref} is longer than 16 characters",
        "{count} invoice numbers are longer than 16 characters",
    ),
}
_OTHER_PROBLEM = _Problem("1 sales entry needs a check", "{count} sales entries need a check")
_CARD_ORDER = {code: position for position, code in enumerate(_PROBLEMS)}

# title for one, title for several
_MARKETPLACE_TITLES: dict[str, tuple[str, str]] = {
    "MARKETPLACE_RATE_UNCLEAR": (
        "1 {name} invoice has an unclear GST rate",
        "{count} {name} invoices have an unclear GST rate",
    ),
    "MARKETPLACE_STATE_MISSING": (
        "1 {name} invoice has no delivery state",
        "{count} {name} invoices have no delivery state",
    ),
    "MARKETPLACE_INVOICE_UNCLEAR": (
        "1 {name} invoice does not add up",
        "{count} {name} invoices do not add up",
    ),
    "MARKETPLACE_OTHER_GSTIN": (
        "1 {name} row belongs to another GST number",
        "{count} {name} rows belong to another GST number",
    ),
    "MARKETPLACE_BUYER_GSTIN_INVALID": (
        "1 {name} invoice has a wrong customer GST number",
        "{count} {name} invoices have a wrong customer GST number",
    ),
    "MARKETPLACE_UPLOAD_AGAIN": (
        "Upload the {name} report again",
        "Upload the {name} report again",
    ),
}
_OTHER_MARKETPLACE_TITLE = (
    "1 {name} invoice needs a check",
    "{count} {name} invoices need a check",
)


@dataclass(frozen=True)
class _Entry:
    """One order (or parcel, or payment) with a problem."""

    key: str
    ref: str
    amount: Decimal
    text: str = ""
    blocks: bool = False


def _entry_key(problem: ReconciliationException) -> tuple[str, str]:
    """Return (key, visible reference). Entries without any number count by their text."""
    for name in ("order_id", "awb", "entity_id"):
        ref = str(problem.metadata.get(name) or "").strip()
        if ref:
            return f"{name}:{ref}", ref
    return f"text:{problem.narration}", ""


def _entries(problems: Iterable[ReconciliationException]) -> list[_Entry]:
    """One entry per order, with its biggest amount."""
    found: dict[str, _Entry] = {}
    for problem in problems:
        key, ref = _entry_key(problem)
        amount = abs(_q(problem.amount_diff))
        known = found.get(key)
        found[key] = _Entry(
            key=key,
            ref=ref,
            amount=max(amount, known.amount) if known else amount,
            text=known.text if known else problem.narration.strip(),
            blocks=problem.severity == SafeEndState.HARD_INTEGRITY_BLOCK
            or (known is not None and known.blocks),
        )
    return list(found.values())


def _line_entries(
    lines: Iterable[GSPOutwardSupplyLine], is_wrong: Callable[[GSPOutwardSupplyLine], bool]
) -> list[_Entry]:
    """One entry per invoice with at least one wrong row; the amount is the whole invoice."""
    totals: dict[str, Decimal] = {}
    wrong: set[str] = set()
    for line in lines:
        amount = line.taxable_value + line.cgst + line.sgst + line.igst + line.cess
        totals[line.doc_no] = _q(totals.get(line.doc_no, ZERO) + abs(amount))
        if is_wrong(line):
            wrong.add(line.doc_no)
    return [_Entry(doc_no, doc_no, totals[doc_no]) for doc_no in totals if doc_no in wrong]


def _problem_card(
    code: str, entries: list[_Entry], periods: Sequence[str]
) -> FounderInboxItem:
    problem = _PROBLEMS.get(code, _OTHER_PROBLEM)
    newest = periods[0]
    several = len(periods) > 1
    count = len(entries)
    refs = sorted({entry.ref for entry in entries if entry.ref})
    total = _q(sum((entry.amount for entry in entries), ZERO))
    saved_code = problem.code or code
    changes_return = affects_gst_return(saved_code)
    title = (
        problem.one.format(ref=refs[0] if refs else "without a number")
        if count == 1
        else problem.many.format(count=count)
    )
    if several:
        title = f"{title} ({month_range_label(periods)})"
    reason = (entries[0].text if count == 1 else "") or problem.why
    if not reason:
        reason = "Open the orders and check them." if changes_return else f"{title}."
    if not changes_return and saved_code not in _SHOP_SETTING_CODES and NOT_YOUR_GST not in reason:
        reason = f"{reason} {NOT_YOUR_GST}"
    payload: dict[str, object] = {
        "target_tab": "this_month",
        "return_period": newest,
        "return_periods": list(periods),
        "code": saved_code,
        "order_ids": refs[:MAX_ORDER_IDS],
        "count": count,
        "amount": str(total),
    }
    if problem.fix:
        payload["fix"] = problem.fix
    if count == 1:
        payload["order_id"] = refs[0] if refs else ""
    must_fix = changes_return or any(entry.blocks for entry in entries)
    return FounderInboxItem(
        id=f"sales-{problem.group or code.lower()}-{newest}",
        category=FounderInboxCategory.MONEY_RECOVERY,
        urgency=FounderInboxUrgency.HIGH if must_fix else FounderInboxUrgency.NORMAL,
        title=title,
        plain_reason=reason,
        rupee_impact=total if total > ZERO else None,
        rupee_impact_label=(
            "Needs your confirmation"
            if total == ZERO
            else f"{format_inr(total)} not received yet"
            if code == "PREPAID_UNSETTLED"
            else f"{format_inr(total)} affected"
        ),
        action_kind=problem.action,
        action_label=f"Open {month_label(newest)}" if several else problem.button,
        action_payload=payload,
        ca_technical_details=(
            f"Sales {', '.join(periods)}: {saved_code} | Count: {count} | Order(s): "
            f"{', '.join(refs[:MAX_CA_ORDER_IDS]) or 'none'}"
            + (f" | {problem.ca_note}" if problem.ca_note else "")
        ),
    )


def _total_card(
    periods: Sequence[str],
    *,
    kind: str,
    title: str,
    reason: str,
    total: Decimal,
    label: str,
) -> FounderInboxItem:
    newest = periods[0]
    several = len(periods) > 1
    return FounderInboxItem(
        id=f"sales-{kind}-{newest}",
        category=FounderInboxCategory.MONEY_RECOVERY,
        urgency=FounderInboxUrgency.NORMAL,
        title=f"{title} ({month_range_label(periods)})" if several else title,
        plain_reason=reason,
        rupee_impact=_q(total),
        rupee_impact_label=label,
        action_kind="review_cod",
        action_label=f"Open {month_label(newest)}" if several else "Open this month",
        action_payload={
            "target_tab": "this_month",
            "return_period": newest,
            "return_periods": list(periods),
        },
        ca_technical_details=f"Sales {', '.join(periods)}: {kind} {format_inr(total)}",
    )


def _marketplace_card(
    code: str, problems: list[ReconciliationException], month: WorkspaceSalesMonth
) -> FounderInboxItem:
    count = 0
    for problem in problems:
        # A long list is cut: its last entry says how many more there are.
        name = "more_count" if problem.metadata.get("summary") else "row_count"
        count += int(str(problem.metadata.get(name) or 1))
    channels = sorted(
        {str(problem.metadata.get("channel") or "") for problem in problems} - {""}
    ) or list(month.marketplace_channels)
    name = _CHANNEL_NAMES.get(channels[0], "marketplace") if len(channels) == 1 else "marketplace"
    one, many = _MARKETPLACE_TITLES.get(code, _OTHER_MARKETPLACE_TITLE)
    total = _q(sum((abs(problem.amount_diff) for problem in problems), ZERO))
    return FounderInboxItem(
        id=f"marketplace-{code.lower()}-{month.return_period}",
        category=FounderInboxCategory.MONEY_RECOVERY,
        urgency=FounderInboxUrgency.HIGH,
        title=(one if count == 1 else many).format(count=count, name=name),
        plain_reason=problems[0].narration,
        rupee_impact=total if total > ZERO else None,
        rupee_impact_label=(
            f"{format_inr(total)} affected"
            if total > ZERO
            else "Needs your confirmation"
        ),
        action_kind="open_setup",
        action_label="Open marketplace reports",
        action_payload={
            "section": "marketplaces",
            "channel": channels[0] if channels else "",
            "return_period": month.return_period,
            "return_periods": [month.return_period],
            "code": code,
            "count": count,
        },
        ca_technical_details=(
            f"Marketplace sales {month.return_period}: {code} | Count: {count} | "
            f"Channel: {', '.join(channels) or 'unknown'}"
        ),
    )


def sales_month_cards(
    month: WorkspaceSalesMonth, *, prior_turnover: Decimal
) -> list[FounderInboxItem]:
    """Return-changing problems of one month, then its marketplace problems."""
    cards: list[FounderInboxItem] = []
    groups: dict[str, list[ReconciliationException]] = {}
    for problem in month.exceptions:
        code = problem.code
        if code in _OWN_CARD_CODES or not affects_gst_return(code):
            continue
        if code == "TAX_RATE_MISMATCH" and problem.metadata.get("direction") == "under_collected":
            code = _TOO_LITTLE_GST
        groups.setdefault(code, []).append(problem)
    entries = {code: _entries(problems) for code, problems in groups.items()}

    def has_wrong_gst_number(line: GSPOutwardSupplyLine) -> bool:
        number = line.recipient_gstin.strip()
        return bool(number) and not validate_gstin(number).valid

    def needs_tax_code(line: GSPOutwardSupplyLine) -> bool:
        # A sale with a wrong customer number is filed as a sale to a normal customer.
        is_b2b = line.supply_kind in _REGISTERED_KINDS and validate_gstin(line.recipient_gstin).valid
        return not validate_hsn_digits(line.hsn_code, prior_turnover, is_b2b=is_b2b)

    for code, is_wrong in (
        (WRONG_CUSTOMER_GSTIN, has_wrong_gst_number),
        (MISSING_TAX_CODE, needs_tax_code),
    ):
        wrong = _line_entries(month.outward_lines, is_wrong)
        if wrong:
            entries[code] = wrong
    last = len(_CARD_ORDER)
    for code in sorted(entries, key=lambda item: (_CARD_ORDER.get(item, last), item)):
        cards.append(_problem_card(code, entries[code], [month.return_period]))

    marketplace: dict[str, list[ReconciliationException]] = {}
    for problem in month.marketplace_problems:
        marketplace.setdefault(problem.code, []).append(problem)
    for code, problems in marketplace.items():
        cards.append(_marketplace_card(code, problems, month))
    return cards


def _newest_with_sales(months: Sequence[WorkspaceSalesMonth]) -> str:
    return next((m.return_period for m in months if m.outward_lines or m.exceptions), "")


def sales_money_cards(months: Sequence[WorkspaceSalesMonth]) -> list[FounderInboxItem]:
    """Problems that are only about money: one card per kind over all months, newest first.

    A shop setting counts only in the newest month with sales. When that month is clean, the
    setting was corrected; the older orders cannot be changed any more.
    """
    cards: list[FounderInboxItem] = []
    cod_months = [m.return_period for m in months if m.cod_pending_total > ZERO]
    if cod_months:
        total = _q(sum((m.cod_pending_total for m in months), ZERO))
        amount = format_inr(total)
        cards.append(
            _total_card(
                cod_months,
                kind="cod-pending",
                title="Shiprocket COD cash not yet paid to your bank",
                reason=(
                    f"Customers paid {amount} in cash on delivery, but Shiprocket has not paid "
                    f"it to your bank yet. {NOT_YOUR_GST}"
                ),
                total=total,
                label=f"{amount} cash pending",
            )
        )
    weight_months = [m.return_period for m in months if m.weight_discrepancy_total > ZERO]
    if weight_months:
        total = _q(sum((m.weight_discrepancy_total for m in months), ZERO))
        amount = format_inr(total)
        cards.append(
            _total_card(
                weight_months,
                kind="weight-dispute",
                title="Courier overcharged for parcel weight",
                reason=(
                    f"Your courier billed {amount} extra for weight differences. Raise a "
                    f"dispute in Shiprocket to get it back. {NOT_YOUR_GST}"
                ),
                total=total,
                label=f"{amount} dispute",
            )
        )

    newest = _newest_with_sales(months)
    found: dict[str, dict[str, list[ReconciliationException]]] = {}
    for month in months:
        for problem in month.exceptions:
            code = problem.code
            if code in _OWN_CARD_CODES or affects_gst_return(code):
                continue
            if code in _SHOP_SETTING_CODES and month.return_period != newest:
                continue
            found.setdefault(code, {}).setdefault(month.return_period, []).append(problem)
    last = len(_CARD_ORDER)
    for code in sorted(found, key=lambda item: (_CARD_ORDER.get(item, last), item)):
        problems = [problem for group in found[code].values() for problem in group]
        cards.append(_problem_card(code, _entries(problems), list(found[code])))
    return cards


def sales_month_risk(
    month: WorkspaceSalesMonth, *, with_shop_settings: bool = True
) -> Decimal:
    """Money affected in one month. Every order counts once, with its biggest amount."""
    problems = [
        problem
        for problem in month.exceptions
        if with_shop_settings or problem.code not in _SHOP_SETTING_CODES
    ]
    in_cod_total = {
        _entry_key(problem)[0]
        for problem in problems
        if problem.code == "COD_REMITTANCE_PENDING"
    }
    entries = _entries(problem for problem in problems if problem.code not in _OWN_CARD_CODES)
    other = sum((entry.amount for entry in entries if entry.key not in in_cod_total), ZERO)
    return _q(month.cod_pending_total + month.weight_discrepancy_total + other)


def sales_risk(months: Sequence[WorkspaceSalesMonth]) -> Decimal:
    """Money affected in all months together, by the rules of the cards."""
    newest = _newest_with_sales(months)
    return _q(
        sum(
            (sales_month_risk(m, with_shop_settings=m.return_period == newest) for m in months),
            ZERO,
        )
    )
