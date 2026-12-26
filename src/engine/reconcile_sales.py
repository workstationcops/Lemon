"""Deterministic Shopify + Shiprocket COD/RTO + Razorpay Clearing reconciliation engine.

Implements exact Decimal double-entry clearing for Indian D2C brands:
- Recognizes tax invoices on non-cancelled INR orders with canonical Indian state mapping
- Strictly enforces CGST == SGST on every intra-state document (GSTN GSTR-1 compliant)
- Splits Prepaid, COD, and Partial-COD receivables safely (blocks invalid splits cleanly)
- Auto-generates Section 34 CGST Act Credit Notes (Indian FY numbering <= 16 chars) on RTO Delivered
- Prevents premature GST reversal on RTO In-Transit / RTO Undelivered shipments
- Clears Razorpay payments & refunds with gateway fee + 18% GST ITC + duplicate/UTR guards
- Audits cancelled orders so real bank cash, refunds, or courier fees are never silently dropped
- Tracks Shiprocket COD remittances, pending COD cash, provisional freight, and weight disputes
- Guarantees every posted voucher satisfies Dr == Cr to the exact paisa
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from itertools import islice, product
from typing import Any

from src.engine.gst import (
    B2CL_INVOICE_THRESHOLD_INR,
    GST_2_0_EFFECTIVE_DATE,
    GST_RATE_SLABS_PCT,
    GST_STATE_PREFIX_MAP,
    THRESHOLD_RATE_RULES,
    _normalize_gst_state,
    lookup_hsn,
    validate_gstin,
)
from src.engine.ledger import Ledger
from src.engine.payment_match import OrderReferenceIndex, SettlementMatch
from src.engine.shopify_sync import _propose_hsn_from_product
from src.ingest.shopify_csv import INDIAN_STATE_CODES, normalize_country
from src.schema import (
    CreditNote,
    CreditNoteTaxLine,
    GSPOutwardSupplyLine,
    HSNEntry,
    PaymentMode,
    Posting,
    RazorpaySettlement,
    ReconciliationException,
    SafeEndState,
    SalesReconSummary,
    ShipmentStatus,
    ShiprocketShipment,
    ShopifyOrder,
    ShopifyOrderLine,
    SKUHsnOverrideRecord,
    TaxSupplyType,
    TriageBucket,
    Voucher,
    default_today_ist,
)

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
TWO = Decimal("2")
ONE = Decimal("1")
ROUNDING_TOLERANCE = Decimal("0.05")
HUNDRED = Decimal("100")
VALID_GST_RATE_SLABS: frozenset[Decimal] = GST_RATE_SLABS_PCT
SEPARATE_SHIPPING_RATE = Decimal("0.18")
COURIER_SERVICE_CODE = "996812"
MAX_RATE_COMBINATIONS = 4096
MAX_REFUND_COMBINATIONS = 20000
_LEGAL_INVOICE_RE = re.compile(r"^[A-Za-z0-9/-]{1,16}$")

VALID_CANONICAL_STATES = set(INDIAN_STATE_CODES.values())
CANCELLED_FINANCIAL_STATUSES = {"voided"}
CANCELLED_FULFILLMENT_STATUSES = {"cancelled", "canceled"}
STATE_CODE_TO_GST_PREFIX: dict[str, str] = {
    code: prefix for prefix, (code, _name) in GST_STATE_PREFIX_MAP.items() if prefix != "28"
}
COUNTRY_DISPLAY_NAMES: dict[str, str] = {
    "US": "United States",
    "GB": "United Kingdom",
    "AE": "United Arab Emirates",
    "SG": "Singapore",
    "CA": "Canada",
    "AU": "Australia",
    "DE": "Germany",
    "FR": "France",
    "NL": "Netherlands",
    "NZ": "New Zealand",
    "MY": "Malaysia",
    "SA": "Saudi Arabia",
    "QA": "Qatar",
    "KW": "Kuwait",
    "OM": "Oman",
    "BH": "Bahrain",
    "HK": "Hong Kong",
    "JP": "Japan",
    "NP": "Nepal",
    "BD": "Bangladesh",
    "LK": "Sri Lanka",
    "BT": "Bhutan",
}


def _q(amount: Decimal) -> Decimal:
    return amount.quantize(PAISE, rounding=ROUND_HALF_UP)


def _plain_rate(rate_pct: Decimal) -> str:
    text = format(rate_pct, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def nearest_gst_slab(taxable: Decimal, tax: Decimal) -> Decimal | None:
    """The slab whose tax on ``taxable`` is within Rs 0.03 of ``tax``, else None.

    Smallest difference wins; ties resolve deterministically to the lower slab.
    """
    if taxable <= ZERO:
        return Decimal("0") if abs(tax) <= Decimal("0.03") else None
    best: Decimal | None = None
    best_diff: Decimal | None = None
    for slab in sorted(VALID_GST_RATE_SLABS):
        expected = taxable * slab / HUNDRED
        diff = abs(tax - expected)
        if diff <= Decimal("0.03") and (best_diff is None or diff < best_diff):
            best = slab
            best_diff = diff
    return best


def product_key(sku: str, title: str) -> str:
    """SKU if there is one, else the product name; upper-case, inner spaces collapsed."""
    raw = sku.strip() if sku and sku.strip() else title
    return " ".join(raw.strip().upper().split())


RETURN_AFFECTING_CODES: frozenset[str] = frozenset(
    {
        "ILLEGAL_GST_RATE_SLAB",
        "ZERO_TAX_ON_TAXABLE_GOODS",
        "TAX_RATE_MISMATCH",
        "INVALID_SELLER_STATE",
        "INVALID_ORDER_DATE",
        "DUPLICATE_SHOPIFY_ORDER",
        "NON_INR_ORDER",
        "INVALID_ORDER_AMOUNTS",
        "MISSING_BUYER_STATE",
        "EXPORT_ORDER_NEEDS_CHOICE",
        "EXPORT_TAX_CHARGED",
        "EXPORT_TAX_MISSING",
        "ORDER_MATH_DRIFT",
        "INVALID_PARTIAL_COD_SPLIT",
        "INVALID_PARTIAL_REFUND_AMOUNT",
        "PARTIAL_REFUND_AMOUNT_UNKNOWN",
        "REFUND_WITHOUT_CREDIT_NOTE",
        "REFUND_AMOUNT_MISMATCH",
        "MIXED_RATE_REFUND_SPLIT",
        "CANCELLED_ORDER_HAS_SETTLEMENT",
    }
)
# A question about a refund belongs to the return its credit note is in, often a later month.
CREDIT_NOTE_QUESTION_CODES: frozenset[str] = frozenset({"MIXED_RATE_REFUND_SPLIT"})
_MONEY_ONLY_RETURN_CODES: frozenset[str] = frozenset(
    {
        "PREPAID_UNSETTLED",
        "ORDER_MISSING_SHIPMENT",
        "UNMATCHED_RAZORPAY_SETTLEMENT",
        "UNMATCHED_SHIPROCKET_SHIPMENT",
        "PAYMENT_MATCHES_SEVERAL_ORDERS",
        "DUPLICATE_RAZORPAY_ENTITY",
        "DUPLICATE_SHIPROCKET_AWB",
        "DUPLICATE_SHIPROCKET_ORDER",
        "CROSS_SOURCE_UTR_COLLISION",
        "UNEXPECTED_COD_REMITTANCE",
        "RTO_IN_TRANSIT_PENDING_RECEIPT",
        "SHIPMENT_LOST_CLAIM_REQUIRED",
        "PREPAID_RTO_REFUND_PENDING",
        "CANCELLED_ORDER_HAS_COURIER_CHARGES",
        "PARTIAL_COD_SPLIT_UNKNOWN",
        "OLD_GST_RATE_CHARGED",
        "SHIPPING_WITHOUT_GST",
    }
)
_MONEY_ONLY_RETURN_PREFIXES = ("COD_", "RAZORPAY_", "UTR_", "SHIPROCKET_")


def affects_gst_return(code: str) -> bool:
    """Return True when a reconciliation exception changes the GST return (fail safe)."""
    cleaned = code.strip().upper()
    if cleaned in RETURN_AFFECTING_CODES:
        return True
    if cleaned in _MONEY_ONLY_RETURN_CODES:
        return False
    if cleaned.startswith(_MONEY_ONLY_RETURN_PREFIXES):
        return False
    return True


def _norm_id(raw_id: str) -> str:
    return raw_id.strip().lstrip("#").strip().upper()


def sanitize_gst_invoice_number(raw: str) -> str:
    """Normalize a document number to GSTN-legal ``^[A-Za-z0-9/-]{1,16}$`` deterministically."""
    original = raw or ""
    text = original.strip().lstrip("#").strip()
    cleaned = re.sub(r"[^A-Za-z0-9/-]+", "-", text)
    cleaned = re.sub(r"-+", "-", cleaned).strip("-/")
    if not cleaned:
        cleaned = "INV"
    cleaned = cleaned.upper()
    if len(cleaned) > 16:
        digest = hashlib.sha256(original.encode("utf-8")).hexdigest().upper()[:4]
        prefix = cleaned[: 16 - len(digest) - 1].rstrip("-/") or "INV"
        cleaned = f"{prefix}-{digest}"
        if len(cleaned) > 16:
            cleaned = cleaned[:16]
    if not _LEGAL_INVOICE_RE.fullmatch(cleaned):
        digest = hashlib.sha256(original.encode("utf-8")).hexdigest().upper()[:8]
        cleaned = f"INV-{digest}"[:16]
    return cleaned


def _indian_fy_code(dt: date) -> str:
    """Return 4-digit Indian financial year tag (e.g. Dec 2026 -> '2627', Feb 2027 -> '2627')."""
    if dt.month >= 4:
        return f"{dt.year % 100:02d}{(dt.year + 1) % 100:02d}"
    return f"{(dt.year - 1) % 100:02d}{dt.year % 100:02d}"


def _split_gst_and_taxable(
    order_total: Decimal,
    raw_tax: Decimal,
    seller_code: str,
    buyer_code: str,
) -> tuple[TaxSupplyType, Decimal, Decimal, Decimal, Decimal]:
    """Compute (supply_type, taxable_value, cgst, sgst, igst) with strict CGST == SGST."""
    tax = _q(raw_tax)
    if seller_code == buyer_code:
        cgst = _q(tax / TWO)
        sgst = cgst
        if _q(cgst + sgst) > order_total and cgst >= PAISE:
            cgst = _q(cgst - PAISE)
            sgst = cgst
        taxable_value = _q(order_total - cgst - sgst)
        return TaxSupplyType.INTRA_STATE, taxable_value, cgst, sgst, ZERO
    taxable_value = _q(order_total - tax)
    return TaxSupplyType.INTER_STATE, taxable_value, ZERO, ZERO, tax


def _post_balanced(
    ledger: Ledger,
    posting_date: date,
    purpose: str,
    entries: list[tuple[str, Decimal]],
) -> None:
    """Post a voucher from signed (account, +dr / -cr) entries, collapsing duplicates."""
    net_by_account: dict[str, Decimal] = {}
    for account, signed_amount in entries:
        q_amt = _q(signed_amount)
        if q_amt == ZERO:
            continue
        net_by_account[account] = _q(net_by_account.get(account, ZERO) + q_amt)

    lines = tuple(
        Posting(
            account=acc,
            dr=val if val > ZERO else ZERO,
            cr=-val if val < ZERO else ZERO,
        )
        for acc, val in net_by_account.items()
        if val != ZERO
    )
    if not lines:
        return
    ledger.post(Voucher(posting_date=posting_date, purpose=purpose, lines=lines))


def _check_order_math(order: ShopifyOrder) -> Decimal:
    """Validate order total against Shopify tax-inclusive and tax-exclusive export styles."""
    candidates: list[Decimal] = [
        abs(_q(order.total - (order.subtotal + order.shipping))),
        abs(_q(order.total - (order.subtotal + order.shipping + order.taxes))),
    ]
    if order.discount_amount > ZERO:
        candidates.append(
            abs(_q(order.total - (order.subtotal - order.discount_amount + order.shipping)))
        )
        if order.discount_amount != order.taxes:
            candidates.append(
                abs(
                    _q(
                        order.total
                        - (order.subtotal - order.discount_amount + order.shipping + order.taxes)
                    )
                )
            )
    return min(candidates)


def _order_style_diffs(order: ShopifyOrder) -> tuple[Decimal, Decimal]:
    """Return (exclusive_style_diff, inclusive_style_diff) for Shopify pricing detection."""
    base = order.subtotal + order.shipping
    exc_diff = abs(_q(order.total - (base + order.taxes)))
    inc_diff = abs(_q(order.total - base))
    if order.discount_amount > ZERO:
        disc_base = order.subtotal - order.discount_amount + order.shipping
        exc_diff = min(exc_diff, abs(_q(order.total - (disc_base + order.taxes))))
        inc_diff = min(inc_diff, abs(_q(order.total - disc_base)))
    return exc_diff, inc_diff


def _is_tax_inclusive(order: ShopifyOrder) -> bool:
    """True when line prices include GST; False when order math adds GST on top."""
    if order.taxes > ZERO:
        exc_diff, inc_diff = _order_style_diffs(order)
        if exc_diff <= ROUNDING_TOLERANCE and inc_diff > ROUNDING_TOLERANCE:
            return False
    return True


def _lookup_sku_override(
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None,
    key: str,
) -> SKUHsnOverrideRecord | None:
    if not key or not sku_overrides:
        return None
    direct = sku_overrides.get(key)
    if direct is not None:
        return direct
    for map_key, candidate in sku_overrides.items():
        if " ".join(map_key.strip().upper().split()) == key or product_key(
            candidate.sku, ""
        ) == key:
            return candidate
    return None


def _resolve_line_hsn_rate_source(
    line: ShopifyOrderLine,
    order: ShopifyOrder,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None,
) -> tuple[HSNEntry | None, Decimal | None, str]:
    """Return (HSNEntry | None, custom_rate | None, hsn_code_display)."""
    override = _lookup_sku_override(
        sku_overrides, product_key(line.sku, line.title)
    )
    if override is not None:
        eff_from = override.effective_from
        eff_to = override.effective_to
        active = (eff_from is None or order.order_date >= eff_from) and (
            eff_to is None or order.order_date <= eff_to
        )
        if active:
            override_hsn = override.hsn_code.strip()
            candidate_entry = (
                lookup_hsn(override_hsn, supply_date=order.order_date)
                if override_hsn
                else None
            )
            entry = (
                candidate_entry
                if candidate_entry is not None
                and (
                    override_hsn.startswith(candidate_entry.code)
                    or candidate_entry.code.startswith(override_hsn)
                )
                else None
            )
            if override.custom_gst_rate is not None:
                entry_or_candidate = entry or candidate_entry
                return entry_or_candidate, override.custom_gst_rate, override_hsn or (
                    entry_or_candidate.code
                    if entry_or_candidate is not None
                    else ""
                )
            if entry is not None:
                return entry, None, override_hsn
            if override_hsn:
                return None, None, override_hsn
    hsn_clean = line.hsn_code.strip()
    if hsn_clean:
        entry = lookup_hsn(hsn_clean, supply_date=order.order_date)
        if entry is not None:
            return entry, None, entry.code
    return None, None, ""


def _order_line_grosses(
    order: ShopifyOrder,
    *,
    tax_inclusive: bool,
) -> tuple[list[Decimal], list[bool]]:
    """Compute gross line values after line discount and pro-rata order-level discount."""
    line_grosses: list[Decimal] = []
    fallback_flags: list[bool] = []
    for line in order.lines:
        qty = line.quantity if line.quantity > ZERO else ONE
        used_fallback = False
        if line.unit_price > ZERO:
            gross = _q(line.unit_price * qty - line.line_discount)
            if gross < ZERO:
                gross = ZERO
        elif len(order.lines) == 1:
            used_fallback = True
            if tax_inclusive:
                fallback = _q(order.total - order.shipping)
                if fallback <= ZERO:
                    fallback = _q(order.subtotal)
            else:
                fallback = _q(order.subtotal + line.gst_from_price)
                if fallback <= ZERO:
                    fallback = _q(order.total - order.shipping)
            gross = fallback if fallback > ZERO else ZERO
        else:
            gross = ZERO
        line_grosses.append(gross)
        fallback_flags.append(used_fallback)

    if order.discount_amount > ZERO:
        line_discount_total = ZERO
        for line in order.lines:
            if line.unit_price > ZERO and line.line_discount > ZERO:
                line_discount_total = _q(line_discount_total + line.line_discount)
        remaining_discount = _q(order.discount_amount - line_discount_total)
        raw_line_total = ZERO
        for gross, used_fb in zip(line_grosses, fallback_flags, strict=True):
            if not used_fb:
                raw_line_total = _q(raw_line_total + gross)
        # GST taken out of the price is still part of what these discounts were applied to.
        expected_goods_base = (
            _q(order.total - order.shipping)
            if tax_inclusive
            else _q(
                order.total
                - order.shipping
                - order.taxes
                + sum((line.gst_from_price for line in order.lines), ZERO)
            )
        )
        discount_not_already_applied = (
            remaining_discount > ZERO
            and raw_line_total > ZERO
            and abs(_q((raw_line_total - remaining_discount) - expected_goods_base))
            < abs(_q(raw_line_total - expected_goods_base))
        )
        if discount_not_already_applied:
            shares: list[Decimal] = []
            for gross, used_fb in zip(line_grosses, fallback_flags, strict=True):
                if used_fb:
                    shares.append(ZERO)
                else:
                    shares.append(_q(remaining_discount * gross / raw_line_total))
            allocated = _q(sum(shares, ZERO))
            residual = _q(remaining_discount - allocated)
            if residual != ZERO:
                for idx, (gross, used_fb) in enumerate(
                    zip(line_grosses, fallback_flags, strict=True)
                ):
                    if not used_fb and gross > ZERO:
                        shares[idx] = _q(shares[idx] + residual)
                        break
            line_grosses = [
                max(ZERO, _q(gross - share))
                for gross, share in zip(line_grosses, shares, strict=True)
            ]
    line_grosses = [
        max(ZERO, _q(gross - line.gst_from_price))
        for gross, line in zip(line_grosses, order.lines, strict=True)
    ]
    return line_grosses, fallback_flags


def _entry_rate(
    entry: HSNEntry,
    line: ShopifyOrderLine,
    gross: Decimal,
    *,
    tax_inclusive: bool,
) -> Decimal:
    """Return the fractional GST rate of a product, also when it depends on the price."""
    if entry.rate_rule not in THRESHOLD_RATE_RULES:
        return entry.flat_rate
    unit_value = gross / (line.quantity if line.quantity > ZERO else ONE)
    limit = entry.threshold_pretax
    if tax_inclusive:
        limit = _q(entry.threshold_pretax * (ONE + entry.low_rate))
    return entry.low_rate if unit_value <= limit else entry.high_rate


def _resolve_line_rate_for_outward(
    line: ShopifyOrderLine,
    order: ShopifyOrder,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None,
    *,
    gross: Decimal,
    tax_inclusive: bool,
    forced_rate: Decimal | None = None,
) -> tuple[Decimal | None, HSNEntry | None, str]:
    """Resolve a single order line's exact fractional GST rate and HSN display."""
    entry, custom_rate, hsn_display = _resolve_line_hsn_rate_source(
        line, order, sku_overrides
    )
    display = hsn_display or line.hsn_code.strip() or (entry.code if entry is not None else "")
    if forced_rate is not None:
        return forced_rate, entry, display
    if order.zero_gst_confirmed and order.taxes <= ZERO:
        return ZERO, entry, display
    if line.tax_rate_pct is not None:
        return (
            (line.tax_rate_pct / HUNDRED).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            entry,
            display,
        )
    if line.taxable is False:
        return ZERO, entry, display
    if custom_rate is not None:
        return custom_rate, entry, display
    if entry is not None:
        return _entry_rate(entry, line, gross, tax_inclusive=tax_inclusive), entry, display
    return None, None, display


def _gst_in(amount: Decimal, rate: Decimal, *, tax_inclusive: bool) -> Decimal:
    return _q(amount - _q(amount / (ONE + rate))) if tax_inclusive else _q(amount * rate)


def _charged_by_rate(order: ShopifyOrder) -> dict[Decimal, Decimal]:
    """GST per rate from Shopify's tax columns. Empty when they do not explain the GST.

    Inside one state Shopify writes "CGST 2.5%" and "SGST 2.5%": together they are the 5% rate.
    """
    charged: dict[Decimal, Decimal] = {}
    for tax_line in order.tax_lines:
        if tax_line.amount == ZERO:
            continue
        if tax_line.rate_pct is None or tax_line.rate_pct not in VALID_GST_RATE_SLABS:
            return {}
        rate = tax_line.rate_pct / HUNDRED
        charged[rate] = charged.get(rate, ZERO) + tax_line.amount
    if abs(sum(charged.values(), ZERO) - order.taxes) > _gst_tolerance(order):
        return {}
    return charged


def _gst_tolerance(order: ShopifyOrder) -> Decimal:
    """Shopify rounds the GST of every item, so a few paise per order are normal."""
    return max(Decimal("0.10"), Decimal("0.02") * Decimal(len(order.lines)))


def with_charged_rates(
    order: ShopifyOrder,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None = None,
) -> ShopifyOrder:
    """The order as it goes into the books: the rates that were charged, and, when the founder
    answered that GST is due, the missing GST taken out of the price the customer paid.
    """
    order = explain_charged_gst(order, sku_overrides)
    if order.gst_in_price:
        order = _with_due_gst(order, sku_overrides)
    return order


def _is_outside_india(order: ShopifyOrder) -> bool:
    return normalize_country(order.shipping_country) not in {"", "IN"}


def line_gst_rates(
    order: ShopifyOrder,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None = None,
) -> list[tuple[Decimal | None, Decimal | None, Decimal]]:
    """(rate charged, rate Lemon knows, amount paid with GST) for each product line.

    Takes an order from ``explain_charged_gst``. A known rate comes from the founder's product
    codes or the code in Shopify's file, never from a guess.
    """
    tax_inclusive = _is_tax_inclusive(order)
    grosses, _fallback = _order_line_grosses(order, tax_inclusive=tax_inclusive)
    result: list[tuple[Decimal | None, Decimal | None, Decimal]] = []
    for line, gross in zip(order.lines, grosses, strict=True):
        charged: Decimal | None = None
        if order.taxes <= ZERO:
            charged = ZERO
        elif line.tax_rate_pct is not None:
            charged = line.tax_rate_pct / HUNDRED
        elif line.taxable is False:
            charged = ZERO
        paid = gross
        if not tax_inclusive and charged is not None:
            paid = gross + _gst_in(gross, charged, tax_inclusive=False)
        entry, known, _display = _resolve_line_hsn_rate_source(line, order, sku_overrides)
        if known is None and entry is not None:
            known = _entry_rate(entry, line, paid, tax_inclusive=True)
        result.append((charged, known, paid))
    return result


def line_rate_texts(
    order: ShopifyOrder,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None = None,
) -> list[tuple[str | None, str | None]]:
    """For each product line: the GST rate charged and the rate Lemon knows, in percent."""
    order = explain_charged_gst(order, sku_overrides)
    return [
        (
            None if charged is None else _plain_rate(charged * HUNDRED),
            None if known is None else _plain_rate(known * HUNDRED),
        )
        for charged, known, _paid in line_gst_rates(order, sku_overrides)
    ]


def products_with_unknown_rate(
    order: ShopifyOrder,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None = None,
) -> list[str]:
    """Products sold without GST whose rate Lemon does not know."""
    order = explain_charged_gst(order, sku_overrides)
    return [
        line.title.strip() or line.sku.strip()
        for line, (charged, known, _paid) in zip(
            order.lines, line_gst_rates(order, sku_overrides), strict=True
        )
        if charged == ZERO and known is None
    ]


def _with_due_gst(
    order: ShopifyOrder,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None,
) -> ShopifyOrder:
    """Take the GST that was not charged out of the price. The order total never changes.

    Nothing changes outside India, or while a rate that is needed is unknown. Products charged
    more than their rate stay as charged.
    """
    if not order.lines or _is_outside_india(order):
        return order
    rates = line_gst_rates(order, sku_overrides)
    if any(charged is None or (charged == ZERO and known is None) for charged, known, _ in rates):
        return order
    tax_inclusive = _is_tax_inclusive(order)
    grosses, _fallback = _order_line_grosses(order, tax_inclusive=tax_inclusive)
    main_index = max(range(len(grosses)), key=lambda index: (grosses[index], -index))

    lines: list[ShopifyOrderLine] = []
    new_rates: list[Decimal] = []
    added_to_lines = ZERO
    for line, gross, (charged, known, paid) in zip(order.lines, grosses, rates, strict=True):
        was_charged = charged or ZERO
        update: dict[str, Any] = {}
        rate = was_charged
        if known is not None and known > was_charged:
            rate = known
            added = _gst_in(paid, known, tax_inclusive=True) - _gst_in(
                gross, was_charged, tax_inclusive=tax_inclusive
            )
            added_to_lines += added
            if not tax_inclusive:
                update["gst_from_price"] = _q(line.gst_from_price + added)
        update["tax_rate_pct"] = _q(rate * HUNDRED)
        lines.append(line.model_copy(update=update))
        new_rates.append(rate)

    main_charged = rates[main_index][0] or ZERO
    shipping_rate = new_rates[main_index]
    added_to_shipping = ZERO
    if order.shipping > ZERO:
        if order.taxes <= ZERO:
            was = ZERO
        else:
            was = (
                main_charged
                if order.shipping_rate_pct is None
                else order.shipping_rate_pct / HUNDRED
            )
            # Shipping follows the main product unless it was charged a rate of its own.
            if not (new_rates[main_index] > main_charged and was == main_charged):
                shipping_rate = was
        if shipping_rate > was:
            had = _gst_in(order.shipping, was, tax_inclusive=tax_inclusive)
            paid = order.shipping if tax_inclusive else order.shipping + had
            added_to_shipping = _gst_in(paid, shipping_rate, tax_inclusive=True) - had
        else:
            shipping_rate = was

    if added_to_lines + added_to_shipping <= ZERO:
        return order
    changes: dict[str, Any] = {
        "lines": tuple(lines),
        "shipping_rate_pct": _q(shipping_rate * HUNDRED),
        "taxes": _q(order.taxes + added_to_lines + added_to_shipping),
    }
    if not tax_inclusive:
        changes["subtotal"] = _q(order.subtotal - added_to_lines)
        changes["shipping"] = _q(order.shipping - added_to_shipping)
    return order.model_copy(update=changes)


def explain_charged_gst(
    order: ShopifyOrder,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None = None,
) -> ShopifyOrder:
    """Find the GST rate of each product and of shipping that explains the charged GST.

    Shopify's file has the GST per rate, or only one total, never per product. Shipping often
    has another rate than the products, or no GST at all. Known product rates are tried first,
    then the rates that were charged, then 0% for products sold without GST. A product Shopify
    marks as not taxable was charged 0%. When nothing explains the GST, the order stays as it is
    and waits for the founder. GST is due on shipping too, so it is added where Shopify charged
    none. When several answers fit, the one in which the named refunded product is worth the
    refund wins.
    """
    if (
        not order.lines
        or order.taxes <= ZERO
        or all(line.tax_rate_pct is not None for line in order.lines)
    ):
        return order
    tax_inclusive = _is_tax_inclusive(order)
    grosses, _fallback = _order_line_grosses(order, tax_inclusive=tax_inclusive)
    main_index = max(range(len(grosses)), key=lambda index: (grosses[index], -index))
    tolerance = _gst_tolerance(order)
    charged = _charged_by_rate(order)
    one_rate = nearest_gst_slab(_q(order.total - order.taxes), order.taxes)
    seen_rates = sorted(charged) or ([one_rate / HUNDRED] if one_rate is not None else [])
    is_foreign = _is_outside_india(order)
    named = " ".join(order.refund_item.split()).upper()

    known_first: list[list[Decimal]] = []
    for line, gross in zip(order.lines, grosses, strict=True):
        rate, _entry, _display = _resolve_line_rate_for_outward(
            line, order, sku_overrides, gross=gross, tax_inclusive=tax_inclusive
        )
        if rate is not None or len(seen_rates) == 1:
            known_first.append(seen_rates if rate is None else [rate])
            continue
        code = _propose_hsn_from_product(line.title, "")
        entry = lookup_hsn(code, supply_date=order.order_date) if code else None
        usual = (
            _entry_rate(entry, line, gross, tax_inclusive=tax_inclusive)
            if entry is not None
            else None
        )
        if seen_rates:
            known_first.append(sorted(seen_rates, key=lambda item: (item != usual, item)))
        else:
            known_first.append([usual] if usual is not None else [])

    def explains(rates: tuple[Decimal, ...], shipping_rate: Decimal | None) -> bool:
        expected: dict[Decimal, Decimal] = {}
        for gross, rate in zip(grosses, rates, strict=True):
            gst = _gst_in(gross, rate, tax_inclusive=tax_inclusive)
            expected[rate] = expected.get(rate, ZERO) + gst
        if shipping_rate is not None:
            gst = _gst_in(order.shipping, shipping_rate, tax_inclusive=tax_inclusive)
            expected[shipping_rate] = expected.get(shipping_rate, ZERO) + gst
        if not charged:
            return abs(sum(expected.values(), ZERO) - order.taxes) <= tolerance
        return all(
            abs(expected.get(rate, ZERO) - charged.get(rate, ZERO)) <= tolerance
            for rate in expected.keys() | charged.keys()
        )

    def named_product_covers_refund(
        rates: tuple[Decimal, ...], shipping_rate: Decimal
    ) -> bool:
        if named in {"", "*"} or order.refunded_amount <= ZERO:
            return True
        value = ZERO
        for line, gross, rate in zip(order.lines, grosses, rates, strict=True):
            if product_key(line.sku, line.title) == named:
                value += gross
                if not tax_inclusive:
                    value += _gst_in(gross, rate, tax_inclusive=False)
        shipping = order.shipping
        if not tax_inclusive:
            shipping += _gst_in(order.shipping, shipping_rate, tax_inclusive=False)
        return value == ZERO or value >= order.refunded_amount - shipping - tolerance

    not_taxable = [line.taxable is False for line in order.lines]
    passes = [
        [[ZERO] if skip else options for skip, options in zip(not_taxable, choice, strict=True)]
        for choice in (known_first, [seen_rates] * len(order.lines))
    ]
    passes.append(
        [
            [ZERO] if skip else list(dict.fromkeys([*known, *seen_rates, ZERO]))
            for skip, known in zip(not_taxable, known_first, strict=True)
        ]
    )
    for options in passes:
        second_best: ShopifyOrder | None = None
        for rates in islice(product(*options), MAX_RATE_COMBINATIONS):
            main_rate = rates[main_index]
            shipping_rates: list[Decimal | None] = [main_rate]
            if order.shipping > ZERO:
                shipping_rates += sorted(charged) or [SEPARATE_SHIPPING_RATE]
                if not is_foreign:
                    shipping_rates.append(None)
            for shipping_rate in shipping_rates:
                if not explains(rates, shipping_rate):
                    continue
                update: dict[str, Any] = {
                    "lines": tuple(
                        line.model_copy(update={"tax_rate_pct": _q(rate * HUNDRED)})
                        for line, rate in zip(order.lines, rates, strict=True)
                    ),
                    "shipping_rate_pct": _q(
                        (main_rate if shipping_rate is None else shipping_rate) * HUNDRED
                    ),
                }
                if shipping_rate is None:
                    added = _gst_in(order.shipping, main_rate, tax_inclusive=True)
                    update["taxes"] = _q(order.taxes + added)
                    if not tax_inclusive:
                        update["shipping"] = _q(order.shipping - added)
                found = order.model_copy(update=update)
                if named_product_covers_refund(
                    rates, main_rate if shipping_rate is None else shipping_rate
                ):
                    return found
                second_best = second_best or found
        if second_best is not None:
            return second_best
    return order


def _illegal_slab_exception(
    order: ShopifyOrder,
    rate_pct: Decimal,
) -> ReconciliationException:
    return ReconciliationException(
        source="shopify",
        code="ILLEGAL_GST_RATE_SLAB",
        severity=SafeEndState.NEEDS_REVIEW,
        bucket=TriageBucket.C,
        amount_diff=_q(order.taxes),
        narration=(
            f"Order {order.order_id} has Rs {_q(order.taxes)} GST on Rs "
            f"{_q(order.total - order.taxes)}, which is {_plain_rate(rate_pct)}%. "
            "No GST rate matches that, so it is not in the return yet. "
            "Add the product tax codes so Lemon can split it."
        ),
        metadata={
            "order_id": order.order_id,
            "implied_rate_pct": str(rate_pct),
            "valid_slabs": [str(slab) for slab in sorted(VALID_GST_RATE_SLABS)],
            "collected_tax": str(_q(order.taxes)),
        },
    )


def _rows_with_fitting_gst(
    order: ShopifyOrder, rows: list[GSPOutwardSupplyLine]
) -> tuple[list[GSPOutwardSupplyLine], ReconciliationException | None]:
    """Never let a row into the return whose GST is not its rate on its value."""
    for row in rows:
        gst = _q(row.cgst + row.sgst + row.igst)
        expected = ZERO
        if row.supply_kind != "exp_wop" and row.gst_rate_pct is not None:
            expected = _q(row.taxable_value * row.gst_rate_pct / HUNDRED)
        if abs(gst - expected) > _gst_tolerance(order):
            value = _q(order.total - order.taxes)
            implied_pct = _q(order.taxes * HUNDRED / value) if value > ZERO else ZERO
            return [], _illegal_slab_exception(order, implied_pct)
    return rows, None


def _groups_from_tax_columns(
    order: ShopifyOrder,
    line_groups: dict[tuple[Decimal, str], dict[str, Any]],
    order_taxable_value: Decimal,
) -> dict[tuple[Decimal, str], dict[str, Any]]:
    """Use the value of every rate that Shopify's tax columns name.

    For orders where no single shipping rate explains the GST, for example when Shopify spreads
    shipping over the rates of the products. Empty when the columns do not cover the whole order.
    """
    charged = _charged_by_rate(order)
    tolerance = _gst_tolerance(order)
    values = {rate: _q(gst / rate) for rate, gst in charged.items() if rate > ZERO}
    margin = sum((tolerance / rate for rate in values), ZERO)
    if not values or abs(sum(values.values(), ZERO) - order_taxable_value) > margin:
        return {}
    groups: dict[tuple[Decimal, str], dict[str, Any]] = {}
    for rate, value in values.items():
        same_rate = {key: dict(row) for key, row in line_groups.items() if key[0] == rate}
        rest = _q(value - sum((Decimal(row["taxable"]) for row in same_rate.values()), ZERO))
        if not same_rate or rest < -tolerance / rate:
            same_rate = {
                (rate, ""): {"taxable": ZERO, "gross": ZERO, "qty": ONE, "hsn": "", "uqc": ""}
            }
            rest = value
        main = max(same_rate, key=lambda key: (Decimal(same_rate[key]["taxable"]), key[1]))
        same_rate[main]["taxable"] = _q(Decimal(same_rate[main]["taxable"]) + rest)
        for row in same_rate.values():
            row["tax"] = _q(Decimal(row["taxable"]) * rate)
            row["gross"] = _q(Decimal(row["taxable"]) + Decimal(row["tax"]))
        groups.update(same_rate)
    return groups


def _build_outward_lines_for_order(
    order: ShopifyOrder,
    *,
    doc_no: str,
    recipient_gstin: str,
    place_of_supply: str,
    order_hsn: str,
    order_uqc: str,
    order_qty: Decimal,
    order_taxable_value: Decimal,
    order_cgst: Decimal,
    order_sgst: Decimal,
    order_igst: Decimal,
    supply_is_intra: bool,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None,
    export_kind: str = "",
    forced_rate: Decimal | None = None,
) -> tuple[list[GSPOutwardSupplyLine], ReconciliationException | None]:
    """Emit one outward GST line per distinct (valid GST rate slab, HSN) for an order."""
    tax_inclusive = _is_tax_inclusive(order)
    groups: dict[tuple[Decimal, str], dict[str, Any]] = {}
    shipping = order.shipping
    if order.taxes <= ZERO:
        forced_rate = ZERO  # The return shows what was charged; a separate check asks why.

    if order.lines:
        line_grosses, _fallback = _order_line_grosses(order, tax_inclusive=tax_inclusive)
        unresolved = False
        for line, gross in zip(order.lines, line_grosses, strict=True):
            rate, entry, display = _resolve_line_rate_for_outward(
                line,
                order,
                sku_overrides,
                gross=gross,
                tax_inclusive=tax_inclusive,
                forced_rate=forced_rate,
            )
            if rate is None:
                unresolved = True
                continue
            qty = line.quantity if line.quantity > ZERO else ONE
            if gross > ZERO:
                if tax_inclusive:
                    taxable = _q(gross / (ONE + rate))
                    line_tax = _q(gross - taxable)
                else:
                    taxable = _q(gross)
                    line_tax = _q(gross * rate)
            else:
                taxable = ZERO
                line_tax = ZERO
            display_clean = display.strip()
            group_key = (rate, display_clean)
            bucket = groups.setdefault(
                group_key,
                {
                    "taxable": ZERO,
                    "tax": ZERO,
                    "gross": ZERO,
                    "qty": ZERO,
                    "hsn": display_clean,
                    "uqc": "",
                },
            )
            bucket["taxable"] = _q(Decimal(bucket["taxable"]) + taxable)
            bucket["tax"] = _q(Decimal(bucket["tax"]) + line_tax)
            bucket["gross"] = _q(Decimal(bucket["gross"]) + gross)
            bucket["qty"] = _q(Decimal(bucket["qty"]) + qty)
            if not str(bucket["hsn"]) and display_clean:
                bucket["hsn"] = display_clean
            if not str(bucket["uqc"]) and entry is not None and entry.uqc.strip():
                bucket["uqc"] = entry.uqc.strip().upper()
        if forced_rate is None and order.shipping_rate_pct is None:
            by_columns = _groups_from_tax_columns(order, groups, order_taxable_value)
            if by_columns:
                groups, unresolved, shipping = by_columns, False, ZERO
        if unresolved:
            groups = {}

    def _principal_key(keys: list[tuple[Decimal, str]]) -> tuple[Decimal, str]:
        return max(
            keys,
            key=lambda gk: (Decimal(groups[gk]["gross"]), -gk[0], gk[1]),
        )

    if groups and shipping > ZERO:
        ship_key = _principal_key(list(groups.keys()))
        if forced_rate is None and order.shipping_rate_pct is not None:
            ship_rate = order.shipping_rate_pct / HUNDRED
            same_rate = [key for key in groups if key[0] == ship_rate]
            ship_key = (
                _principal_key(same_rate) if same_rate else (ship_rate, COURIER_SERVICE_CODE)
            )
        ship_tax = _gst_in(shipping, ship_key[0], tax_inclusive=tax_inclusive)
        ship_bucket = groups.setdefault(
            ship_key,
            {
                "taxable": ZERO,
                "tax": ZERO,
                "gross": ZERO,
                "qty": ONE,
                "hsn": ship_key[1],
                "uqc": "NA",
            },
        )
        ship_bucket["taxable"] = _q(
            Decimal(ship_bucket["taxable"])
            + shipping
            - (ship_tax if tax_inclusive else ZERO)
        )
        ship_bucket["tax"] = _q(Decimal(ship_bucket["tax"]) + ship_tax)
        ship_bucket["gross"] = _q(Decimal(ship_bucket["gross"]) + shipping)

    order_tax_heads_total = _q(order_cgst + order_sgst + order_igst)

    if not groups:
        if order_taxable_value <= ZERO:
            if order.taxes > ZERO:
                implied_pct = Decimal("0.00")
                return [], _illegal_slab_exception(order, implied_pct)
            slab_pct = ZERO
        else:
            slab = nearest_gst_slab(order_taxable_value, order_tax_heads_total)
            if slab is None:
                implied_pct = _q(
                    order_tax_heads_total * HUNDRED / order_taxable_value
                )
                return [], _illegal_slab_exception(order, implied_pct)
            slab_pct = slab
        fallback_key = (slab_pct / HUNDRED, order_hsn)
        fallback_bucket: dict[str, Any] = {
            "taxable": order_taxable_value,
            "tax": order_tax_heads_total,
            "gross": order.total,
            "qty": order_qty,
            "hsn": order_hsn,
            "uqc": order_uqc,
            "rate_pct": slab_pct,
        }
        groups = {fallback_key: fallback_bucket}

    rate_pcts: dict[tuple[Decimal, str], Decimal] = {}
    for group_key, bucket in groups.items():
        pct = bucket.get(
            "rate_pct",
            (group_key[0] * HUNDRED).quantize(PAISE, rounding=ROUND_HALF_UP),
        )
        pct = Decimal(pct)
        if pct not in VALID_GST_RATE_SLABS:
            return [], _illegal_slab_exception(order, pct)
        rate_pcts[group_key] = pct

    def _kind_for(rate: Decimal) -> str:
        if export_kind:
            return export_kind
        if rate == ZERO:
            return "nil_rated"
        return "b2b" if recipient_gstin else "b2c"

    ordered_groups = sorted(groups.keys())
    if len(ordered_groups) == 1:
        only_key = ordered_groups[0]
        bucket = groups[only_key]
        pct = rate_pcts[only_key]
        hsn = str(bucket["hsn"] or order_hsn)
        uqc = str(bucket["uqc"] or order_uqc).upper() or "PCS"
        qty = Decimal(bucket["qty"]) if Decimal(bucket["qty"]) > ZERO else order_qty
        return _rows_with_fitting_gst(order, [
            GSPOutwardSupplyLine(
                doc_no=doc_no,
                invoice_number=doc_no,
                doc_date=order.external_invoice_date or order.order_date,
                supply_kind=_kind_for(only_key[0]),
                recipient_gstin=recipient_gstin,
                place_of_supply=place_of_supply,
                hsn_code=hsn,
                uqc=uqc,
                quantity=qty,
                taxable_value=order_taxable_value,
                cgst=order_cgst,
                sgst=order_sgst,
                igst=order_igst,
                cess=ZERO,
                reverse_charge=False,
                inv_typ="R",
                orig_doc_no="",
                cdnur_typ="",
                gst_rate_pct=pct,
            )
        ])

    # Multiple resolved (rate, HSN) groups: allocate order totals exactly across groups.
    sum_taxable = _q(
        sum((Decimal(groups[gk]["taxable"]) for gk in ordered_groups), ZERO)
    )
    sum_tax = _q(sum((Decimal(groups[gk]["tax"]) for gk in ordered_groups), ZERO))
    principal_key = _principal_key(ordered_groups)
    taxable_by_group: dict[tuple[Decimal, str], Decimal] = {
        gk: Decimal(groups[gk]["taxable"]) for gk in ordered_groups
    }
    residual_taxable = _q(order_taxable_value - sum_taxable)
    if residual_taxable != ZERO:
        taxable_by_group[principal_key] = max(
            ZERO, _q(taxable_by_group[principal_key] + residual_taxable)
        )

    def _allocate(total: Decimal) -> dict[tuple[Decimal, str], Decimal]:
        if total == ZERO:
            return {gk: ZERO for gk in ordered_groups}
        if sum_tax > ZERO:
            weights = {gk: Decimal(groups[gk]["tax"]) for gk in ordered_groups}
        elif sum_taxable > ZERO:
            weights = {gk: Decimal(groups[gk]["taxable"]) for gk in ordered_groups}
        else:
            weights = {gk: ONE for gk in ordered_groups}
        weight_total = sum(weights.values(), ZERO)
        if weight_total <= ZERO:
            weights = {gk: ONE for gk in ordered_groups}
            weight_total = Decimal(len(ordered_groups))
        alloc = {
            gk: _q(total * weights[gk] / weight_total) for gk in ordered_groups
        }
        allocated = _q(sum(alloc.values(), ZERO))
        residual = _q(total - allocated)
        if residual != ZERO:
            alloc[principal_key] = _q(alloc[principal_key] + residual)
        return alloc

    if supply_is_intra:
        cgst_alloc = _allocate(order_cgst)
        sgst_alloc = _allocate(order_sgst)
        igst_alloc = {gk: ZERO for gk in ordered_groups}
    else:
        cgst_alloc = {gk: ZERO for gk in ordered_groups}
        sgst_alloc = {gk: ZERO for gk in ordered_groups}
        igst_alloc = _allocate(order_igst)

    output: list[GSPOutwardSupplyLine] = []
    for group_key in ordered_groups:
        bucket = groups[group_key]
        hsn = str(bucket["hsn"])
        uqc = str(bucket["uqc"] or order_uqc).upper() or "PCS"
        qty = Decimal(bucket["qty"]) if Decimal(bucket["qty"]) > ZERO else order_qty
        output.append(
            GSPOutwardSupplyLine(
                doc_no=doc_no,
                invoice_number=doc_no,
                doc_date=order.external_invoice_date or order.order_date,
                supply_kind=_kind_for(group_key[0]),
                recipient_gstin=recipient_gstin,
                place_of_supply=place_of_supply,
                hsn_code=hsn,
                uqc=uqc,
                quantity=qty,
                taxable_value=taxable_by_group[group_key],
                cgst=cgst_alloc[group_key],
                sgst=sgst_alloc[group_key],
                igst=igst_alloc[group_key],
                cess=ZERO,
                reverse_charge=False,
                inv_typ="R",
                orig_doc_no="",
                cdnur_typ="",
                gst_rate_pct=rate_pcts[group_key],
            )
        )
    return _rows_with_fitting_gst(order, output)


def _credit_note_tax_lines(
    breakdown_lines: list[GSPOutwardSupplyLine],
) -> tuple[CreditNoteTaxLine, ...]:
    return tuple(
        CreditNoteTaxLine(
            gst_rate_pct=(
                line.gst_rate_pct if line.gst_rate_pct is not None else ZERO
            ),
            hsn_code=line.hsn_code,
            uqc=line.uqc or "PCS",
            quantity=line.quantity,
            taxable_value=line.taxable_value,
            cgst=line.cgst,
            sgst=line.sgst,
            igst=line.igst,
        )
        for line in breakdown_lines
    )


def _split_partial_refund_share(
    share: Decimal,
    rate_fraction: Decimal,
    *,
    supply_is_intra: bool,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Split a tax-inclusive refund share into taxable + tax heads like a sale."""
    if share <= ZERO:
        return ZERO, ZERO, ZERO, ZERO
    taxable = _q(share / (ONE + rate_fraction))
    tax = _q(share - taxable)
    if supply_is_intra:
        cgst = _q(tax / TWO)
        sgst = cgst
        if _q(cgst + sgst) > share and cgst >= PAISE:
            cgst = _q(cgst - PAISE)
            sgst = cgst
        adjusted_taxable = _q(share - cgst - sgst)
        return adjusted_taxable, cgst, sgst, ZERO
    return taxable, ZERO, ZERO, tax


def _has_valid_gstin(raw: str) -> bool:
    cleaned = raw.strip().upper()
    return bool(cleaned) and validate_gstin(cleaned).valid


def _entry_allows_rate(entry: HSNEntry, rate_fraction: Decimal) -> bool:
    if entry.rate_rule in THRESHOLD_RATE_RULES:
        return rate_fraction in {entry.low_rate, entry.high_rate}
    return rate_fraction == entry.flat_rate


def _old_gst_rate_exception(
    order: ShopifyOrder,
    breakdown_lines: list[GSPOutwardSupplyLine],
) -> ReconciliationException | None:
    old_rates = {Decimal("12"), Decimal("28")}
    offending: list[GSPOutwardSupplyLine] = []
    for line in breakdown_lines:
        rate_pct = line.gst_rate_pct
        if rate_pct is None or rate_pct not in old_rates:
            continue
        hsn = line.hsn_code.strip()
        entry = lookup_hsn(hsn, supply_date=order.order_date) if hsn else None
        if entry is not None and _entry_allows_rate(
            entry, rate_pct / HUNDRED
        ):
            continue
        offending.append(line)
    if not offending:
        return None
    collected = _q(
        sum(
            (line.cgst + line.sgst + line.igst for line in offending),
            ZERO,
        )
    )
    if collected <= ZERO:
        collected = _q(order.taxes)
    rate_texts = sorted(
        {
            _plain_rate(line.gst_rate_pct)
            for line in offending
            if line.gst_rate_pct is not None
        },
        key=lambda text: Decimal(text),
    )
    if len(rate_texts) == 1:
        rates_text = f"{rate_texts[0]}%"
    else:
        rates_text = (
            ", ".join(f"{text}%" for text in rate_texts[:-1])
            + f" and {rate_texts[-1]}%"
        )
    return ReconciliationException(
        source="shopify",
        code="OLD_GST_RATE_CHARGED",
        severity=SafeEndState.NEEDS_REVIEW,
        bucket=TriageBucket.C,
        amount_diff=collected,
        narration=(
            f"Order {order.order_id} charged {rates_text} GST. For most goods this "
            "rate ended on 22 September 2025. Check the tax settings in Shopify."
        ),
        metadata={
            "order_id": order.order_id,
            "rates": rate_texts,
            "collected_tax": str(collected),
        },
    )


def _sold_without_gst_sentence(order: ShopifyOrder, titles: list[str]) -> str:
    if len(titles) == 1:
        return (
            f'Order {order.order_id}: "{titles[0]}" was sold without GST. Say if it is really '
            "tax free. If not, GST is due on it."
        )
    names = ", ".join(f'"{title}"' for title in titles[:-1]) + f' and "{titles[-1]}"'
    return (
        f"Order {order.order_id}: {names} were sold without GST. Say if they are really tax "
        "free. If not, GST is due on them."
    )


def _audit_shopify_order_tax(
    order: ShopifyOrder,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None,
    *,
    added_gst: Decimal = ZERO,
) -> list[ReconciliationException]:
    """Audit Shopify collected tax against HSN effective-date rate slabs using exact Decimal.

    ``added_gst`` is the part of ``order.taxes`` that the founder's "GST is due" answer took out
    of the price; it was not charged.
    """
    unknown_sentence = (
        f"Order {order.order_id} (Rs {order.total}) was sold without GST. "
        "Say if the products are really tax free."
    )
    if not order.lines:
        if order.zero_gst_confirmed:
            return []
        if order.taxes == ZERO and order.total > ZERO:
            return [
                ReconciliationException(
                    source="shopify",
                    code="ZERO_TAX_ON_TAXABLE_GOODS",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=order.total,
                    narration=unknown_sentence,
                    metadata={
                        "order_id": order.order_id,
                        "collected_tax": str(_q(order.taxes)),
                        "expected_tax": str(ZERO),
                        "hsn_codes": [],
                    },
                )
            ]
        return []

    tax_inclusive = _is_tax_inclusive(order)
    line_grosses, _fallback_flags = _order_line_grosses(order, tax_inclusive=tax_inclusive)
    no_gst_on_order = order.taxes <= ZERO

    expected_total_tax = ZERO
    resolved_rates: list[Decimal] = []
    all_resolved = True
    principal_rate: Decimal | None = None
    principal_basis = ZERO
    hsn_codes: list[str] = []
    # Products sold without GST inside an order that has GST: (title, GST due in their price).
    without_gst: list[tuple[str, Decimal]] = []

    for line, gross in zip(order.lines, line_grosses, strict=True):
        entry, custom_rate, hsn_display = _resolve_line_hsn_rate_source(
            line, order, sku_overrides
        )
        if hsn_display:
            hsn_codes.append(hsn_display)
        charged_nothing = not no_gst_on_order and (
            line.tax_rate_pct == ZERO
            or (line.tax_rate_pct is None and line.taxable is False)
        )
        paid = gross
        price_has_gst = tax_inclusive
        if charged_nothing:
            price_has_gst = True
        elif order.gst_in_price and not tax_inclusive and line.tax_rate_pct is not None:
            # A price rule looks at what one piece cost, which "GST is due" leaves as it was.
            paid = gross + _gst_in(gross, line.tax_rate_pct / HUNDRED, tax_inclusive=False)
            price_has_gst = True

        if custom_rate is not None:
            rate = custom_rate
        elif entry is not None:
            rate = _entry_rate(entry, line, paid, tax_inclusive=price_has_gst)
        else:
            rate = None

        if charged_nothing:
            if not order.zero_gst_confirmed and rate != ZERO:
                due = gross if rate is None else _gst_in(gross, rate, tax_inclusive=True)
                without_gst.append((line.title.strip() or line.sku.strip(), due))
            continue
        if order.zero_gst_confirmed and no_gst_on_order:
            rate = ZERO
        if rate is None:
            all_resolved = False
            continue

        resolved_rates.append(rate)
        if tax_inclusive:
            taxable = _q(gross / (ONE + rate))
            line_tax = _q(gross - taxable)
        else:
            line_tax = _q(gross * rate)
        expected_total_tax = _q(expected_total_tax + line_tax)

        if gross > principal_basis or (
            principal_rate is None and gross >= principal_basis
        ):
            principal_basis = gross
            principal_rate = rate

    ship_rate = (
        principal_rate
        if order.shipping_rate_pct is None
        else order.shipping_rate_pct / HUNDRED
    )
    if order.shipping > ZERO and ship_rate is not None:
        expected_total_tax = _q(
            expected_total_tax + _gst_in(order.shipping, ship_rate, tax_inclusive=tax_inclusive)
        )

    exceptions: list[ReconciliationException] = []

    if no_gst_on_order and order.total > ZERO:
        all_exempt = (
            all_resolved
            and bool(resolved_rates)
            and all(rate == ZERO for rate in resolved_rates)
        )
        if not all_exempt:
            amount_diff = expected_total_tax if expected_total_tax > ZERO else order.total
            narration = unknown_sentence
            if all_resolved and expected_total_tax > ZERO:
                narration = (
                    f"Order {order.order_id} (Rs {order.total}) was sold without GST, but Rs "
                    f"{expected_total_tax} GST is due on it. Say if the products are really "
                    "tax free."
                )
            exceptions.append(
                ReconciliationException(
                    source="shopify",
                    code="ZERO_TAX_ON_TAXABLE_GOODS",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=amount_diff,
                    narration=narration,
                    metadata={
                        "order_id": order.order_id,
                        "collected_tax": str(_q(order.taxes)),
                        "expected_tax": str(_q(expected_total_tax)),
                        "hsn_codes": hsn_codes,
                    },
                )
            )
        return exceptions

    if without_gst:
        due = _q(sum((amount for _title, amount in without_gst), ZERO))
        titles = [title for title, _amount in without_gst]
        exceptions.append(
            ReconciliationException(
                source="shopify",
                code="ZERO_TAX_ON_TAXABLE_GOODS",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=due,
                narration=_sold_without_gst_sentence(order, titles),
                metadata={
                    "order_id": order.order_id,
                    "collected_tax": str(_q(order.taxes)),
                    "expected_tax": str(due),
                    "hsn_codes": hsn_codes,
                    "products": titles,
                },
            )
        )

    if order.taxes > ZERO and all_resolved and resolved_rates:
        diff = _q(order.taxes - expected_total_tax)
        # The founder confirmed the tax code and pays all that was charged.
        accepted = diff > ZERO and order.charged_gst_confirmed
        if abs(diff) > _gst_tolerance(order) and not accepted:
            direction = "over_collected" if diff > ZERO else "under_collected"
            charged = _q(order.taxes - added_gst)
            due = _q(expected_total_tax - added_gst)
            metadata = {
                "order_id": order.order_id,
                "expected_tax": str(_q(expected_total_tax)),
                "collected_tax": str(_q(order.taxes)),
                "direction": direction,
                "hsn_codes": hsn_codes,
            }
            if diff > ZERO:
                narration = (
                    f"Order {order.order_id} was charged Rs {charged} GST, but only Rs {due} "
                    "was due. You must pay all the GST you collected."
                )
                metadata["legal_note"] = "CGST Act Sec 76: tax collected must be paid."
            else:
                narration = (
                    f"Order {order.order_id} was charged Rs {charged} GST, but Rs {due} is due "
                    f"at the rate of its products. Rs {abs(diff)} is missing."
                )
            exceptions.append(
                ReconciliationException(
                    source="shopify",
                    code="TAX_RATE_MISMATCH",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=abs(diff),
                    narration=narration,
                    metadata=metadata,
                )
            )
    return exceptions


def _validate_refund_math(rf: RazorpaySettlement) -> bool:
    """Verify refund net debit matches gross + fee + tax (or gross when fee/tax are 0)."""
    abs_net = abs(_q(rf.net_credit))
    expected_with_fee = _q(rf.gross_amount + rf.gateway_fee + rf.gateway_tax)
    return abs_net == expected_with_fee and rf.gross_amount > ZERO


def order_line_value_with_tax(
    order: ShopifyOrder,
    line_index: int,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None = None,
) -> Decimal:
    """Return a line's full value including GST using the engine's order math."""
    if line_index < 0 or line_index >= len(order.lines):
        return ZERO
    order = with_charged_rates(order, sku_overrides)
    tax_inclusive = _is_tax_inclusive(order)
    line_grosses, _fallback = _order_line_grosses(order, tax_inclusive=tax_inclusive)
    gross = max(ZERO, _q(line_grosses[line_index]))
    if tax_inclusive:
        return gross
    line = order.lines[line_index]
    rate, _entry, _display = _resolve_line_rate_for_outward(
        line,
        order,
        sku_overrides,
        gross=gross,
        tax_inclusive=False,
    )
    if rate is None:
        taxable_base = _q(order.total - order.taxes)
        if order.taxes > ZERO and taxable_base > ZERO:
            rate = order.taxes / taxable_base
        else:
            rate = ZERO
    return _q(gross * (ONE + rate))


def _shipping_value_with_tax(order: ShopifyOrder) -> Decimal:
    """What the customer paid for shipping, GST included."""
    shipping = max(ZERO, _q(order.shipping))
    if order.shipping_rate_pct is None or _is_tax_inclusive(order):
        return shipping
    rate = order.shipping_rate_pct / HUNDRED
    return _q(shipping + _gst_in(shipping, rate, tax_inclusive=False))


def value_of_product_and_shipping(
    order: ShopifyOrder,
    key: str,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None = None,
) -> tuple[Decimal, Decimal, Decimal]:
    """The most that can be refunded for one product, with GST.

    Returns (value of the product, value of the shipping, allowed rounding difference).
    """
    rated = with_charged_rates(order, sku_overrides)
    values = [
        order_line_value_with_tax(rated, index, sku_overrides)
        for index, line in enumerate(rated.lines)
        if product_key(line.sku, line.title) == key
    ]
    return _q(sum(values, ZERO)), _shipping_value_with_tax(rated), _gst_tolerance(order)


def _shares_by_value(amount: Decimal, values: list[Decimal]) -> list[Decimal]:
    """Split ``amount`` in proportion to ``values``; the shares add up to it exactly."""
    total = sum(values, ZERO)
    shares = [_q(amount * value / total) for value in values]
    largest = max(range(len(values)), key=lambda index: (values[index], -index))
    shares[largest] = _q(shares[largest] + amount - sum(shares, ZERO))
    return shares


def _rates_differ(order: ShopifyOrder) -> bool:
    """True when every rate of the order is known and there is more than one."""
    if not order.lines or any(line.tax_rate_pct is None for line in order.lines):
        return False
    rates = {line.tax_rate_pct for line in order.lines}
    if order.shipping > ZERO:
        if order.shipping_rate_pct is None:
            return False
        rates.add(order.shipping_rate_pct)
    return len(rates) > 1


def _whole_pieces(
    order: ShopifyOrder,
    refund: Decimal,
    values: list[Decimal],
    shipping_value: Decimal,
) -> tuple[list[Decimal], Decimal] | None:
    """Whole pieces, with or without the whole shipping, or the shipping alone, that add up to
    the refund.

    None when nothing fits, the search is too large, or two answers give different GST.
    """
    pieces = [
        int(line.quantity)
        if line.quantity > ONE and line.quantity == line.quantity.to_integral_value()
        else 1
        for line in order.lines
    ]
    shipping_parts = (ZERO, shipping_value) if shipping_value > ZERO else (ZERO,)
    size = len(shipping_parts)
    for count in pieces:
        size *= count + 1
        if size > MAX_REFUND_COMBINATIONS:
            return None
    tolerance = _gst_tolerance(order)
    found: tuple[list[Decimal], Decimal] | None = None
    found_by_rate: dict[Decimal | None, Decimal] = {}
    for counts in product(*(range(count, -1, -1) for count in pieces)):
        amounts = [
            _q(value * taken / count)
            for value, taken, count in zip(values, counts, pieces, strict=True)
        ]
        goods = sum(amounts, ZERO)
        for shipping_part in shipping_parts:
            nothing = not any(counts) and not shipping_part
            if nothing or abs(goods + shipping_part - refund) > tolerance:
                continue
            by_rate: dict[Decimal | None, Decimal] = {}
            for line, amount in zip(order.lines, amounts, strict=True):
                by_rate[line.tax_rate_pct] = by_rate.get(line.tax_rate_pct, ZERO) + amount
            if shipping_part > ZERO:
                rate = order.shipping_rate_pct
                by_rate[rate] = by_rate.get(rate, ZERO) + shipping_part
            if found is None:
                found, found_by_rate = (amounts, shipping_part), by_rate
            elif any(
                abs(by_rate.get(rate, ZERO) - found_by_rate.get(rate, ZERO)) > tolerance
                for rate in by_rate.keys() | found_by_rate.keys()
            ):
                return None
    return found


def refund_parts(
    order: ShopifyOrder,
    refund: Decimal,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None = None,
) -> tuple[list[Decimal], Decimal] | None:
    """Which parts of an order a refund consists of: (amount per product line, for shipping).

    The amounts include GST and add up to the refund. For an order whose rates differ
    (see ``_rates_differ``). None when only the founder can tell.
    """
    values = [
        order_line_value_with_tax(order, index, sku_overrides) for index in range(len(order.lines))
    ]
    products = sum(values, ZERO)
    if products <= ZERO:
        return None
    shipping_value = _shipping_value_with_tax(order)
    tolerance = _gst_tolerance(order)

    named = " ".join(order.refund_item.split()).upper()
    mine = [
        value if product_key(line.sku, line.title) == named else ZERO
        for line, value in zip(order.lines, values, strict=True)
    ]
    goods = sum(mine, ZERO) if named else ZERO
    if goods <= ZERO:
        goods, mine = products, values
    if goods < products or refund >= products - tolerance:
        # The named product, or everything that was sold; what is more than that is shipping.
        if refund > goods + shipping_value + tolerance:
            return None
        shipping_part = refund - goods if refund - goods > tolerance else ZERO
        return _shares_by_value(refund - shipping_part, mine), shipping_part

    pieces = _whole_pieces(order, refund, values, shipping_value)
    if pieces is not None:
        amounts, shipping_part = pieces
        parts = [*amounts, shipping_part]
        largest = max(range(len(parts)), key=lambda index: (parts[index], -index))
        parts[largest] = _q(parts[largest] + refund - sum(parts, ZERO))
        return parts[:-1], parts[-1]
    if len({line.tax_rate_pct for line in order.lines}) == 1:
        return _shares_by_value(refund, values), ZERO
    return None


def _credit_note_lines_for_parts(
    order: ShopifyOrder,
    parts: tuple[list[Decimal], Decimal],
    invoice_rows: list[GSPOutwardSupplyLine],
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None,
    *,
    supply_is_intra: bool,
) -> list[CreditNoteTaxLine]:
    """One credit note line per invoice row (rate and tax code) that a part belongs to.

    Empty when a part with money has no invoice row.
    """
    rows = {(row.gst_rate_pct, row.hsn_code): row for row in invoice_rows}
    amounts, shipping_part = parts
    tax_inclusive = _is_tax_inclusive(order)
    grosses, _fallback = _order_line_grosses(order, tax_inclusive=tax_inclusive)
    goods: dict[tuple[Decimal | None, str], Decimal] = {}
    refunded: dict[tuple[Decimal | None, str], Decimal] = {}
    quantities: dict[tuple[Decimal | None, str], Decimal] = {}
    for index, (line, gross, amount) in enumerate(zip(order.lines, grosses, amounts, strict=True)):
        _rate, _entry, display = _resolve_line_rate_for_outward(
            line, order, sku_overrides, gross=gross, tax_inclusive=tax_inclusive
        )
        key = (line.tax_rate_pct, display.strip())
        goods[key] = goods.get(key, ZERO) + gross
        refunded[key] = refunded.get(key, ZERO) + amount
        value = order_line_value_with_tax(order, index, sku_overrides)
        if value > ZERO:
            pieces = line.quantity if line.quantity > ZERO else ONE
            quantities[key] = quantities.get(key, ZERO) + _q(pieces * amount / value)
    if shipping_part > ZERO:
        same_rate = [key for key in goods if key[0] == order.shipping_rate_pct]
        key = (
            max(same_rate, key=lambda item: (goods[item], item[1]))
            if same_rate
            else (order.shipping_rate_pct, COURIER_SERVICE_CODE)
        )
        refunded[key] = refunded.get(key, ZERO) + shipping_part
        if key not in goods and key in rows:
            # Shipping has its own row on the invoice, so that row's quantity goes back too.
            share = shipping_part / _shipping_value_with_tax(order)
            quantities[key] = _q(rows[key].quantity * min(ONE, share))

    paid_back = [key for key, amount in refunded.items() if amount > ZERO]
    if any(key[0] is None or key not in rows for key in paid_back):
        return []
    notes: list[CreditNoteTaxLine] = []
    for key, row in rows.items():
        amount = _q(refunded.get(key, ZERO))
        if amount <= ZERO or row.gst_rate_pct is None:
            continue
        taxable, cgst, sgst, igst = _split_partial_refund_share(
            amount, row.gst_rate_pct / HUNDRED, supply_is_intra=supply_is_intra
        )
        notes.append(
            CreditNoteTaxLine(
                gst_rate_pct=row.gst_rate_pct,
                hsn_code=row.hsn_code,
                uqc=row.uqc or "PCS",
                quantity=_q(quantities.get(key, ZERO)),
                taxable_value=taxable,
                cgst=cgst,
                sgst=sgst,
                igst=igst,
            )
        )
    return notes


def reconcile_d2c_sales(
    orders: list[ShopifyOrder],
    shipments: list[ShiprocketShipment],
    settlements: list[RazorpaySettlement],
    seller_state: str,
    recon_date: date | None = None,
    credit_note_prefix: str = "CN",
    cn_number_allocator: Callable[[date, str], str] | None = None,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None = None,
    credit_note_registry: Callable[[str, date, bool], tuple[str, date, bool]] | None = None,
) -> SalesReconSummary:
    """Reconcile Shopify orders against Shiprocket COD/RTO shipments and Razorpay settlements."""
    as_of_date = recon_date or default_today_ist()
    seller_code = _normalize_gst_state(seller_state)
    ledger = Ledger()
    exceptions: list[ReconciliationException] = []
    credit_notes: list[CreditNote] = []
    outward_supply_lines: list[GSPOutwardSupplyLine] = []

    clean_cn_prefix = re.sub(r"[^A-Z0-9]", "", credit_note_prefix.strip().upper()) or "CN"
    stateless_cn_counters: dict[tuple[str, int], int] = {}

    def _allocate_cn_no(cn_date: date) -> str:
        if cn_number_allocator is not None:
            return cn_number_allocator(cn_date, credit_note_prefix)
        fy_tag = _indian_fy_code(cn_date)
        counter_key = (fy_tag, cn_date.month)
        seq = stateless_cn_counters.get(counter_key, 0) + 1
        stateless_cn_counters[counter_key] = seq
        seq_str = f"{seq:04d}"
        max_prefix_len = 16 - len(fy_tag) - 5 - len(seq_str)
        if max_prefix_len < 1:
            raise ValueError(
                "Credit note sequence exceeds the 16-character GSTN Rule 53(1A) limit."
            )
        return f"{clean_cn_prefix[:max_prefix_len]}-{fy_tag}-{cn_date.month:02d}-{seq_str}"

    def _resolve_cn_identity(
        note_key: str,
        cn_date: date,
        date_is_estimated: bool,
    ) -> tuple[str, date, bool]:
        if credit_note_registry is not None:
            number, resolved_date, resolved_estimated = credit_note_registry(
                note_key, cn_date, date_is_estimated
            )
            return number, resolved_date, bool(resolved_estimated)
        return _allocate_cn_no(cn_date), cn_date, date_is_estimated

    if seller_code not in VALID_CANONICAL_STATES:
        exceptions.append(
            ReconciliationException(
                source="brand_profile",
                code="INVALID_SELLER_STATE",
                severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                bucket=TriageBucket.A,
                amount_diff=ZERO,
                narration=(
                    f"Your brand's GST state '{seller_state}' is not a valid Indian state code. "
                    "Fix your brand state (e.g., MH, KA, DL) before running GST reconciliation."
                ),
                metadata={"seller_state": seller_state},
            )
        )

    # Index Shiprocket shipments with duplicate order & duplicate AWB detection.
    shipment_by_order: dict[str, ShiprocketShipment] = {}
    seen_awbs: dict[str, str] = {}
    seen_sr_utrs: set[str] = set()
    sr_utr_dates: dict[str, date] = {}
    for sr_ship in shipments:
        key = _norm_id(sr_ship.order_id)
        if sr_ship.date_parse_errors:
            exceptions.append(
                ReconciliationException(
                    source="shiprocket",
                    code="INVALID_ORDER_DATE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=sr_ship.order_amount,
                    narration=(
                        f"Shiprocket shipment {sr_ship.awb or sr_ship.order_id} has malformed date "
                        f"value(s) ({'; '.join(sr_ship.date_parse_errors)}). Fix the courier "
                        "export before posting GST or COD entries."
                    ),
                    metadata={
                        "order_id": sr_ship.order_id,
                        "awb": sr_ship.awb,
                        "date_parse_errors": list(sr_ship.date_parse_errors),
                    },
                )
            )
        awb_key = sr_ship.awb.strip().upper()
        if awb_key:
            prev_order = seen_awbs.get(awb_key)
            if prev_order is not None and prev_order != key:
                exceptions.append(
                    ReconciliationException(
                        source="shiprocket",
                        code="DUPLICATE_SHIPROCKET_AWB",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=sr_ship.order_amount,
                        narration=(
                            f"Courier tracking number (AWB) {sr_ship.awb} appears on two different "
                            f"orders ({prev_order} and {sr_ship.order_id}). Check your Shiprocket export."
                        ),
                        metadata={"awb": sr_ship.awb, "order_id": sr_ship.order_id},
                    )
                )
            else:
                seen_awbs[awb_key] = key

        if sr_ship.remittance_utr:
            utr_norm = sr_ship.remittance_utr.strip().upper()
            seen_sr_utrs.add(utr_norm)
            if sr_ship.remittance_date:
                prev_dt = sr_utr_dates.get(utr_norm)
                if prev_dt is not None and prev_dt != sr_ship.remittance_date:
                    exceptions.append(
                        ReconciliationException(
                            source="shiprocket",
                            code="UTR_DATE_MISMATCH",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=sr_ship.cod_remitted_amount,
                            narration=(
                                f"Shiprocket bank UTR {sr_ship.remittance_utr} shows two different payout "
                                f"dates ({prev_dt} vs {sr_ship.remittance_date}). Verify bank statement."
                            ),
                            metadata={"utr": sr_ship.remittance_utr, "order_id": sr_ship.order_id},
                        )
                    )
                else:
                    sr_utr_dates[utr_norm] = sr_ship.remittance_date

        if key in shipment_by_order and sr_ship.is_customer_return:
            continue
        if key in shipment_by_order and not shipment_by_order[key].is_customer_return:
            exceptions.append(
                ReconciliationException(
                    source="shiprocket",
                    code="DUPLICATE_SHIPROCKET_ORDER",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=sr_ship.order_amount,
                    narration=(
                        f"Multiple Shiprocket shipments found for order {sr_ship.order_id} "
                        f"(AWB {sr_ship.awb}). Review for split shipment or duplicate courier label."
                    ),
                    metadata={"order_id": sr_ship.order_id, "awb": sr_ship.awb},
                )
            )
            continue
        shipment_by_order[key] = sr_ship

    # Index Razorpay settlements with duplicate entity_id & UTR integrity guards.
    match_index = OrderReferenceIndex(orders)
    settlements_by_order: dict[str, list[RazorpaySettlement]] = {}
    unmatched_settlements: list[tuple[RazorpaySettlement, SettlementMatch]] = []
    seen_entity_ids: set[str] = set()
    rzp_utr_dates: dict[str, date] = {}
    for st in settlements:
        if st.date_parse_errors:
            exceptions.append(
                ReconciliationException(
                    source="razorpay",
                    code="INVALID_ORDER_DATE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=abs(st.net_credit) if st.net_credit else st.gross_amount,
                    narration=(
                        f"Razorpay entry {st.entity_id or st.order_id} has malformed settlement "
                        f"date value(s) ({'; '.join(st.date_parse_errors)}). Fix the settlement "
                        "export before reconciling bank cash or GST periods."
                    ),
                    metadata={
                        "order_id": st.order_id,
                        "entity_id": st.entity_id,
                        "date_parse_errors": list(st.date_parse_errors),
                    },
                )
            )
        eid = st.entity_id.strip()
        if eid:
            if eid in seen_entity_ids:
                exceptions.append(
                    ReconciliationException(
                        source="razorpay",
                        code="DUPLICATE_RAZORPAY_ENTITY",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=st.gross_amount,
                        narration=(
                            f"Duplicate Razorpay transaction ID {eid} for order {st.order_id} "
                            "(Rs "
                            f"{st.gross_amount}) was skipped so bank cash and GST ITC are not double-counted."
                        ),
                        metadata={"entity_id": eid, "order_id": st.order_id},
                    )
                )
                continue
            seen_entity_ids.add(eid)

        if st.settlement_utr:
            utr_norm = st.settlement_utr.strip().upper()
            if utr_norm in seen_sr_utrs:
                exceptions.append(
                    ReconciliationException(
                        source="razorpay",
                        code="CROSS_SOURCE_UTR_COLLISION",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=abs(st.net_credit),
                        narration=(
                            f"Bank reference UTR {st.settlement_utr} appears in both Razorpay "
                            "and Shiprocket exports. Check for a copy-paste or export mix-up."
                        ),
                        metadata={"utr": st.settlement_utr, "order_id": st.order_id},
                    )
                )
            if st.settlement_date:
                prev_dt = rzp_utr_dates.get(utr_norm)
                if prev_dt is not None and prev_dt != st.settlement_date:
                    exceptions.append(
                        ReconciliationException(
                            source="razorpay",
                            code="UTR_DATE_MISMATCH",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=abs(st.net_credit),
                            narration=(
                                f"Razorpay bank UTR {st.settlement_utr} shows two different payout "
                                f"dates ({prev_dt} vs {st.settlement_date}). Verify bank statement."
                            ),
                            metadata={"utr": st.settlement_utr, "order_id": st.order_id},
                        )
                    )
                else:
                    rzp_utr_dates[utr_norm] = st.settlement_date

        match = match_index.match(st)
        if match.order_key:
            settlements_by_order.setdefault(match.order_key, []).append(st)
        else:
            unmatched_settlements.append((st, match))

    known_order_keys: set[str] = set()
    prepaid_orders = 0
    cod_orders = 0
    delivered_or_dispatched_orders = 0
    rto_orders = 0
    cancelled_or_unshipped_orders = 0

    gross_sales_total = ZERO
    rto_credit_notes_total = ZERO
    prepaid_expected_total = ZERO
    prepaid_settled_net_total = ZERO
    gateway_fees_total = ZERO
    gateway_gst_itc_total = ZERO
    cod_expected_total = ZERO
    cod_remitted_total = ZERO
    cod_pending_total = ZERO
    freight_and_rto_charges_total = ZERO
    weight_discrepancy_total = ZERO
    rounding_drift_total = ZERO

    for order in orders:
        key = _norm_id(order.order_id)
        if key in known_order_keys:
            exceptions.append(
                ReconciliationException(
                    source="shopify",
                    code="DUPLICATE_SHOPIFY_ORDER",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=order.total,
                    narration=(
                        f"Duplicate Shopify order ID {order.order_id} detected in export. "
                        "Skipped duplicate row to prevent double-counting GST sales."
                    ),
                    metadata={"order_id": order.order_id},
                )
            )
            continue
        known_order_keys.add(key)
        charged_gst = order.taxes
        order = explain_charged_gst(order, sku_overrides)
        explained_gst = order.taxes
        # Shipping that Shopify charged no GST on; the founder's answer may add more after it.
        gst_on_free_shipping = _q(order.taxes - charged_gst)
        order = with_charged_rates(order, sku_overrides)
        added_by_answer = _q(order.taxes - explained_gst)
        if gst_on_free_shipping > ZERO and added_by_answer > ZERO:
            gst_on_free_shipping = _gst_in(
                order.shipping,
                (order.shipping_rate_pct or ZERO) / HUNDRED,
                tax_inclusive=_is_tax_inclusive(order),
            )

        if (
            not order.order_date_valid
            or bool(order.date_parse_error)
            or order.order_date < date(2017, 7, 1)
        ):
            exceptions.append(
                ReconciliationException(
                    source="shopify",
                    code="INVALID_ORDER_DATE",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=order.total,
                    narration=(
                        f"Order {order.order_id} has an invalid or pre-GST order date "
                        f"('{order.raw_order_date or order.order_date.isoformat()}'). "
                        f"{order.date_parse_error or 'Date precedes GST inception.'} "
                        "Fix the Shopify export before booking this sale to the ledger."
                    ),
                    metadata={
                        "order_id": order.order_id,
                        "order_date": order.order_date.isoformat(),
                        "raw_order_date": order.raw_order_date,
                        "date_parse_error": order.date_parse_error,
                    },
                )
            )
            continue

        ship = shipment_by_order.get(key)
        order_settlements = settlements_by_order.get(key, [])

        # Determine if order was cancelled before dispatch (never swallow linked cash or charges!).
        is_cancelled = (
            order.financial_status in CANCELLED_FINANCIAL_STATUSES
            or order.fulfillment_status in CANCELLED_FULFILLMENT_STATUSES
            or order.cancelled_at is not None
            or (order.financial_status == "refunded" and ship is None)
            or (ship is not None and ship.status == ShipmentStatus.CANCELLED)
        )
        if is_cancelled:
            cancelled_or_unshipped_orders += 1

            # Audit any courier charges or COD remittances on cancelled shipments.
            if ship is not None and not ship.date_parse_errors:
                cancelled_freight = _q(ship.forward_freight + ship.rto_freight)
                if cancelled_freight > ZERO:
                    _post_balanced(
                        ledger,
                        posting_date=ship.dispatch_date or as_of_date,
                        purpose=f"Provisional Shiprocket Freight on Cancelled {order.order_id}",
                        entries=[
                            ("Logistics_Freight_Expense", cancelled_freight),
                            ("Shiprocket_Wallet_Payable", -cancelled_freight),
                        ],
                    )
                    freight_and_rto_charges_total = _q(
                        freight_and_rto_charges_total + cancelled_freight
                    )
                if ship.weight_discrepancy_charge > ZERO:
                    _post_balanced(
                        ledger,
                        posting_date=ship.dispatch_date or as_of_date,
                        purpose=f"Weight Discrepancy on Cancelled {order.order_id}",
                        entries=[
                            ("Courier_Weight_Dispute_Suspense", ship.weight_discrepancy_charge),
                            ("Shiprocket_Wallet_Payable", -ship.weight_discrepancy_charge),
                        ],
                    )
                    weight_discrepancy_total = _q(
                        weight_discrepancy_total + ship.weight_discrepancy_charge
                    )
                if (
                    cancelled_freight > ZERO
                    or ship.weight_discrepancy_charge > ZERO
                    or ship.cod_remitted_amount > ZERO
                ):
                    exceptions.append(
                        ReconciliationException(
                            source="shiprocket",
                            code="CANCELLED_ORDER_HAS_COURIER_CHARGES",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=_q(
                                cancelled_freight
                                + ship.weight_discrepancy_charge
                                + ship.cod_remitted_amount
                            ),
                            narration=(
                                f"Cancelled order {order.order_id} still has Shiprocket charges "
                                f"or COD activity (AWB {ship.awb}). Check if a replacement label "
                                "was created or dispute unexpected courier billing."
                            ),
                            metadata={"order_id": order.order_id, "awb": ship.awb},
                        )
                    )

            # Audit any Razorpay payments/refunds/adjustments linked to a cancelled order.
            if order_settlements:
                cancelled_paid = ZERO
                cancelled_refunded = ZERO
                for st in order_settlements:
                    if st.date_parse_errors:
                        continue
                    if st.transaction_type == "payment":
                        expected_net = _q(st.gross_amount - st.gateway_fee - st.gateway_tax)
                        if expected_net != _q(st.net_credit):
                            exceptions.append(
                                ReconciliationException(
                                    source="razorpay",
                                    code="RAZORPAY_SETTLEMENT_MATH_ERROR",
                                    severity=SafeEndState.NEEDS_REVIEW,
                                    bucket=TriageBucket.C,
                                    amount_diff=_q(expected_net - st.net_credit),
                                    narration=(
                                        f"Razorpay payment {st.entity_id} on cancelled order "
                                        f"{order.order_id} fails gross - fee - tax == net check."
                                    ),
                                    metadata={"order_id": order.order_id, "entity_id": st.entity_id},
                                )
                            )
                            continue
                        cancelled_paid = _q(cancelled_paid + st.gross_amount)
                        prepaid_settled_net_total = _q(prepaid_settled_net_total + st.net_credit)
                        gateway_fees_total = _q(gateway_fees_total + st.gateway_fee)
                        gateway_gst_itc_total = _q(gateway_gst_itc_total + st.gateway_tax)
                        _post_balanced(
                            ledger,
                            posting_date=st.settlement_date or as_of_date,
                            purpose=f"Razorpay Receipt on Cancelled Order {order.order_id}",
                            entries=[
                                ("Bank_Account", st.net_credit),
                                ("Payment_Gateway_Fee_Expense", st.gateway_fee),
                                ("Input_GST_ITC_Services", st.gateway_tax),
                                ("Customer_Refund_Payable", -st.gross_amount),
                            ],
                        )
                    elif st.transaction_type == "refund":
                        if not _validate_refund_math(st):
                            exceptions.append(
                                ReconciliationException(
                                    source="razorpay",
                                    code="RAZORPAY_REFUND_MATH_ERROR",
                                    severity=SafeEndState.NEEDS_REVIEW,
                                    bucket=TriageBucket.C,
                                    amount_diff=abs(_q(st.net_credit)),
                                    narration=(
                                        f"Razorpay refund {st.entity_id} on cancelled order "
                                        f"{order.order_id} fails gross + fee + tax == debit check."
                                    ),
                                    metadata={"order_id": order.order_id, "entity_id": st.entity_id},
                                )
                            )
                            continue
                        cancelled_refunded = _q(cancelled_refunded + st.gross_amount)
                        gateway_fees_total = _q(gateway_fees_total + st.gateway_fee)
                        gateway_gst_itc_total = _q(gateway_gst_itc_total + st.gateway_tax)
                        _post_balanced(
                            ledger,
                            posting_date=st.settlement_date or as_of_date,
                            purpose=f"Razorpay Refund on Cancelled Order {order.order_id}",
                            entries=[
                                ("Customer_Refund_Payable", st.gross_amount),
                                ("Payment_Gateway_Fee_Expense", st.gateway_fee),
                                ("Input_GST_ITC_Services", st.gateway_tax),
                                ("Bank_Account", -abs(_q(st.net_credit))),
                            ],
                        )
                    else:
                        exceptions.append(
                            ReconciliationException(
                                source="razorpay",
                                code="RAZORPAY_UNHANDLED_TX_TYPE",
                                severity=SafeEndState.NEEDS_REVIEW,
                                bucket=TriageBucket.C,
                                amount_diff=abs(_q(st.net_credit or st.gross_amount)),
                                narration=(
                                    f"Cancelled order {order.order_id} has a Razorpay "
                                    f"'{st.transaction_type}' row ({st.entity_id}). Review manually."
                                ),
                                metadata={"order_id": order.order_id, "entity_id": st.entity_id},
                            )
                        )

                unrefunded = _q(cancelled_paid - cancelled_refunded)
                if abs(unrefunded) > ROUNDING_TOLERANCE:
                    exceptions.append(
                        ReconciliationException(
                            source="razorpay",
                            code="CANCELLED_ORDER_HAS_SETTLEMENT",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=abs(unrefunded),
                            narration=(
                                f"Cancelled order {order.order_id} received Rs {cancelled_paid} "
                                f"on Razorpay but only Rs {cancelled_refunded} was refunded "
                                f"(Rs {abs(unrefunded)} open). Refund customer or verify re-ship."
                            ),
                            metadata={"order_id": order.order_id},
                        )
                    )
            continue

        # Reject non-INR orders from domestic GST posting (needs export LUT / FX review).
        if order.currency.strip().upper() != "INR":
            exceptions.append(
                ReconciliationException(
                    source="shopify",
                    code="NON_INR_ORDER",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=order.total,
                    narration=(
                        f"Order {order.order_id} is billed in {order.currency} (not INR). "
                        "Foreign-currency export orders need LUT/IGST export handling outside "
                        "domestic GST tables."
                    ),
                    metadata={"order_id": order.order_id, "currency": order.currency},
                )
            )
            continue

        if order.total <= ZERO or order.taxes < ZERO or order.taxes > order.total:
            exceptions.append(
                ReconciliationException(
                    source="shopify",
                    code="INVALID_ORDER_AMOUNTS",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=order.total,
                    narration=(
                        f"Order {order.order_id} has broken totals (Total Rs {order.total}, "
                        f"Taxes Rs {order.taxes}). Fix the Shopify order row before filing GST."
                    ),
                    metadata={"order_id": order.order_id},
                )
            )
            continue

        # Validate Indian Place-of-Supply state or recognise a foreign export order.
        country_code = normalize_country(order.shipping_country)
        is_foreign = bool(country_code) and country_code != "IN"
        country_display = COUNTRY_DISPLAY_NAMES.get(
            country_code, order.shipping_country.strip() or country_code
        )
        export_mode = ""
        buyer_state_missing = False
        effective_buyer_state = ""
        if is_foreign:
            choice = order.export_choice.strip()
            if not choice:
                exceptions.append(
                    ReconciliationException(
                        source="shopify",
                        code="EXPORT_ORDER_NEEDS_CHOICE",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=order.total,
                        narration=(
                            f"Order {order.order_id} goes to {country_display}. Sales outside "
                            "India are exports, so it is not in the return yet. Tell Lemon if "
                            "you export without GST (LUT) or charged IGST."
                        ),
                        metadata={
                            "order_id": order.order_id,
                            "country": country_code,
                        },
                    )
                )
                export_mode = "needs_choice"
            elif choice == "without_tax":
                if order.taxes > ZERO:
                    exceptions.append(
                        ReconciliationException(
                            source="shopify",
                            code="EXPORT_TAX_CHARGED",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=_q(order.taxes),
                            narration=(
                                f"Order {order.order_id} charged Rs {_q(order.taxes)} GST, "
                                "but you chose export without GST. Choose export with IGST instead."
                            ),
                            metadata={
                                "order_id": order.order_id,
                                "country": country_code,
                                "collected_tax": str(_q(order.taxes)),
                            },
                        )
                    )
                    export_mode = "charged_without_tax"
                else:
                    export_mode = "exp_wop"
            elif choice == "with_tax":
                if order.taxes <= ZERO:
                    exceptions.append(
                        ReconciliationException(
                            source="shopify",
                            code="EXPORT_TAX_MISSING",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=order.total,
                            narration=(
                                f"Order {order.order_id} is an export with IGST, but no GST was "
                                "collected. Choose export without GST (LUT) or charge IGST."
                            ),
                            metadata={
                                "order_id": order.order_id,
                                "country": country_code,
                                "collected_tax": str(_q(order.taxes)),
                            },
                        )
                    )
                    export_mode = "missing_tax"
                else:
                    export_mode = "exp_wp"
            else:
                exceptions.append(
                    ReconciliationException(
                        source="shopify",
                        code="EXPORT_ORDER_NEEDS_CHOICE",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=order.total,
                        narration=(
                            f"Order {order.order_id} goes to {country_display}. Sales outside "
                            "India are exports, so it is not in the return yet. Tell Lemon if "
                            "you export without GST (LUT) or charged IGST."
                        ),
                        metadata={
                            "order_id": order.order_id,
                            "country": country_code,
                        },
                    )
                )
                export_mode = "needs_choice"
        else:
            buyer_code = _normalize_gst_state(order.buyer_state)
            buyer_state_missing = (
                not buyer_code or buyer_code not in VALID_CANONICAL_STATES
            )
            if buyer_state_missing:
                exceptions.append(
                    ReconciliationException(
                        source="shopify",
                        code="MISSING_BUYER_STATE",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=order.taxes if order.taxes > ZERO else order.total,
                        narration=(
                            f"Order {order.order_id} has no delivery state, so Lemon cannot "
                            "tell which GST applies. It is not in the return yet. Choose the "
                            "state to add it."
                        ),
                        metadata={
                            "order_id": order.order_id,
                            "buyer_state": order.buyer_state,
                        },
                    )
                )
            else:
                effective_buyer_state = buyer_code

        # Validate internal Shopify math (flag drift > Rs 0.05; do not pollute ledger rounding total).
        if order.subtotal > ZERO:
            order_math_diff = _check_order_math(order)
            if order_math_diff > ROUNDING_TOLERANCE:
                exceptions.append(
                    ReconciliationException(
                        source="shopify",
                        code="ORDER_MATH_DRIFT",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=order_math_diff,
                        narration=(
                            f"Order {order.order_id} total Rs {order.total} differs from "
                            f"subtotal/shipping/tax math by Rs {order_math_diff}. "
                            "Check Shopify discounts or custom fees."
                        ),
                        metadata={"order_id": order.order_id},
                    )
                )

        # Audit collected Shopify GST against effective-date HSN rate slabs (domestic only).
        order_audit_exceptions: list[ReconciliationException] = []
        if not is_foreign:
            order_audit_exceptions = _audit_shopify_order_tax(
                order, sku_overrides, added_gst=added_by_answer
            )
            exceptions.extend(order_audit_exceptions)

        # Split receivable safely into Prepaid vs COD (strict Partial-COD validation).
        if order.payment_mode == PaymentMode.PARTIAL_COD:
            if ship is None:
                exceptions.append(
                    ReconciliationException(
                        source="shiprocket",
                        code="PARTIAL_COD_SPLIT_UNKNOWN",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=order.total,
                        narration=(
                            f"Partial-COD order {order.order_id} (Rs {order.total}) has no "
                            "Shiprocket record, so the exact Prepaid vs COD split is unknown. "
                            "The full amount is treated as prepaid for now."
                        ),
                        metadata={"order_id": order.order_id},
                    )
                )
                prepaid_part = _q(order.total)
                cod_part = ZERO
                prepaid_orders += 1
            else:
                if ship.cod_amount < ZERO or ship.cod_amount > order.total:
                    exceptions.append(
                        ReconciliationException(
                            source="shiprocket",
                            code="INVALID_PARTIAL_COD_SPLIT",
                            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                            bucket=TriageBucket.A,
                            amount_diff=_q(ship.cod_amount - order.total),
                            narration=(
                                f"Partial-COD order {order.order_id} has Shiprocket COD amount "
                                f"Rs {ship.cod_amount} exceeding order total Rs {order.total}. "
                                "Fix the corrupted courier/order amount."
                            ),
                            metadata={"order_id": order.order_id, "awb": ship.awb},
                        )
                    )
                    continue
                cod_part = _q(ship.cod_amount)
                prepaid_part = _q(order.total - cod_part)
                prepaid_orders += 1
                cod_orders += 1
        elif order.payment_mode == PaymentMode.COD:
            prepaid_part = ZERO
            cod_part = _q(order.total)
            cod_orders += 1
        else:
            prepaid_part = _q(order.total)
            cod_part = ZERO
            prepaid_orders += 1

        effective_seller = seller_code if seller_code in VALID_CANONICAL_STATES else "MH"

        # Resolve primary HSN/UQC/quantity for GSTR-1 Table 12 & Credit Notes (never fabricate HSNs).
        order_hsn = ""
        order_uqc = "PCS"
        order_qty = ONE
        if order.lines:
            first_line = order.lines[0]
            entry, _custom_rate, hsn_display = _resolve_line_hsn_rate_source(
                first_line, order, sku_overrides
            )
            if entry is not None:
                order_hsn = hsn_display or entry.code
                order_uqc = (entry.uqc or "PCS").strip().upper() or "PCS"
            elif first_line.hsn_code.strip():
                order_hsn = first_line.hsn_code.strip()
            if not order_hsn and hsn_display:
                order_hsn = hsn_display
            total_order_qty = ZERO
            for ln in order.lines:
                total_order_qty = _q(
                    total_order_qty + (ln.quantity if ln.quantity > ZERO else ONE)
                )
            if total_order_qty > ZERO:
                order_qty = total_order_qty

        raw_ext_invoice = order.external_invoice_no.strip()
        legal_invoice_no = sanitize_gst_invoice_number(raw_ext_invoice or order.order_id)
        if raw_ext_invoice and len(raw_ext_invoice) > 16:
            exceptions.append(
                ReconciliationException(
                    source="external_invoices",
                    code="EXTERNAL_INVOICE_NO_TRUNCATED",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ZERO,
                    narration=(
                        f"External invoice number '{raw_ext_invoice}' on order {order.order_id} "
                        f"exceeds 16 characters and was shortened to '{legal_invoice_no}'."
                    ),
                    metadata={
                        "order_id": order.order_id,
                        "raw_invoice_no": raw_ext_invoice,
                        "legal_invoice_no": legal_invoice_no,
                    },
                )
            )
        suspense_tax = ZERO
        breakdown_lines: list[GSPOutwardSupplyLine] = []
        cgst = ZERO
        sgst = ZERO
        igst = ZERO
        if is_foreign:
            supply_type = TaxSupplyType.INTER_STATE
            recipient_gstin = ""
            if export_mode == "exp_wp":
                taxable_value = _q(order.total - order.taxes)
                igst = _q(order.taxes)
                breakdown_lines, slab_exception = _build_outward_lines_for_order(
                    order,
                    doc_no=legal_invoice_no,
                    recipient_gstin="",
                    place_of_supply="96",
                    order_hsn=order_hsn,
                    order_uqc=order_uqc,
                    order_qty=order_qty,
                    order_taxable_value=taxable_value,
                    order_cgst=ZERO,
                    order_sgst=ZERO,
                    order_igst=igst,
                    supply_is_intra=False,
                    sku_overrides=sku_overrides,
                    export_kind="exp_wp",
                )
                if slab_exception is not None:
                    exceptions.append(slab_exception)
                    suspense_tax = _q(order.taxes)
                    taxable_value = _q(order.total - order.taxes)
                    igst = ZERO
                    breakdown_lines = []
                    tax_suspended = True
                else:
                    outward_supply_lines.extend(breakdown_lines)
                    tax_suspended = False
            elif export_mode == "exp_wop":
                taxable_value = _q(order.total)
                breakdown_lines, slab_exception = _build_outward_lines_for_order(
                    order,
                    doc_no=legal_invoice_no,
                    recipient_gstin="",
                    place_of_supply="96",
                    order_hsn=order_hsn,
                    order_uqc=order_uqc,
                    order_qty=order_qty,
                    order_taxable_value=taxable_value,
                    order_cgst=ZERO,
                    order_sgst=ZERO,
                    order_igst=ZERO,
                    supply_is_intra=False,
                    sku_overrides=sku_overrides,
                    export_kind="exp_wop",
                    forced_rate=ZERO,
                )
                if slab_exception is not None:
                    exceptions.append(slab_exception)
                    breakdown_lines = []
                    tax_suspended = True
                else:
                    outward_supply_lines.extend(breakdown_lines)
                    tax_suspended = False
            else:
                tax_suspended = True
                taxable_value = _q(order.total - order.taxes)
                suspense_tax = _q(order.taxes) if order.taxes > ZERO else ZERO
        elif buyer_state_missing:
            supply_type = TaxSupplyType.INTRA_STATE
            taxable_value = _q(order.total - order.taxes)
            suspense_tax = _q(order.taxes)
            tax_suspended = True
        else:
            supply_type, taxable_value, cgst, sgst, igst = _split_gst_and_taxable(
                order_total=order.total,
                raw_tax=order.taxes,
                seller_code=effective_seller,
                buyer_code=effective_buyer_state,
            )
            recipient_gstin = order.buyer_gstin.strip().upper()
            breakdown_lines, slab_exception = _build_outward_lines_for_order(
                order,
                doc_no=legal_invoice_no,
                recipient_gstin=recipient_gstin,
                place_of_supply=STATE_CODE_TO_GST_PREFIX.get(
                    effective_buyer_state, "27"
                ),
                order_hsn=order_hsn,
                order_uqc=order_uqc,
                order_qty=order_qty,
                order_taxable_value=taxable_value,
                order_cgst=cgst,
                order_sgst=sgst,
                order_igst=igst,
                supply_is_intra=effective_seller == effective_buyer_state,
                sku_overrides=sku_overrides,
            )
            if slab_exception is not None:
                exceptions.append(slab_exception)
                suspense_tax = _q(order.taxes)
                taxable_value = _q(order.total - order.taxes)
                cgst = ZERO
                sgst = ZERO
                igst = ZERO
                breakdown_lines = []
                tax_suspended = True
            else:
                outward_supply_lines.extend(breakdown_lines)
                tax_suspended = False
                if gst_on_free_shipping > ZERO:
                    added_gst = gst_on_free_shipping
                    exceptions.append(
                        ReconciliationException(
                            source="shopify",
                            code="SHIPPING_WITHOUT_GST",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=added_gst,
                            narration=(
                                f"Order {order.order_id}: Shopify charged no GST on shipping. "
                                f"GST is due on it too, so Rs {added_gst} is added to the return."
                            ),
                            metadata={"order_id": order.order_id},
                        )
                    )
        cn_export_kind = ""
        if not tax_suspended:
            if is_foreign:
                if export_mode == "exp_wp":
                    cn_export_kind = "EXPWP"
                elif export_mode == "exp_wop":
                    cn_export_kind = "EXPWOP"
            elif (
                effective_buyer_state
                and effective_buyer_state != effective_seller
                and order.total > B2CL_INVOICE_THRESHOLD_INR
                and not _has_valid_gstin(order.buyer_gstin)
            ):
                cn_export_kind = "B2CL"

        if (
            not tax_suspended
            and breakdown_lines
            and order.order_date >= GST_2_0_EFFECTIVE_DATE
            and not order.charged_gst_confirmed
            and not any(
                e.code == "TAX_RATE_MISMATCH" for e in order_audit_exceptions
            )
        ):
            old_rate_exception = _old_gst_rate_exception(order, breakdown_lines)
            if old_rate_exception is not None:
                exceptions.append(old_rate_exception)

        # 1. Book original GST sales invoice voucher (strict Dr == Cr and CGST == SGST).
        sale_entries: list[tuple[str, Decimal]] = []
        if prepaid_part > ZERO:
            sale_entries.append(("Razorpay_Clearing_Asset", prepaid_part))
        if cod_part > ZERO:
            sale_entries.append(("Shiprocket_COD_Clearing_Asset", cod_part))
        sale_entries.append(("Sales_Revenue", -taxable_value))
        if tax_suspended:
            if suspense_tax > ZERO:
                sale_entries.append(("Sales_Tax_Suspense", -suspense_tax))
        else:
            if cgst > ZERO:
                sale_entries.append(("Output_CGST", -cgst))
            if sgst > ZERO:
                sale_entries.append(("Output_SGST", -sgst))
            if igst > ZERO:
                sale_entries.append(("Output_IGST", -igst))

        _post_balanced(
            ledger,
            posting_date=order.order_date,
            purpose=f"Shopify Sale Invoice {order.order_id}",
            entries=sale_entries,
        )
        gross_sales_total = _q(gross_sales_total + order.total)
        prepaid_expected_total = _q(prepaid_expected_total + prepaid_part)

        credit_note_refund_liability = ZERO

        # 2. Reconcile Shiprocket shipment status, RTO Credit Notes, Freight & COD remittance.
        if ship is not None and not ship.date_parse_errors:
            # Note: Freight & weight entries are provisional gross accruals reconciled against
            # the monthly Shiprocket GST tax invoice in F04/F05 to avoid double-counting ITC.
            freight_total = _q(ship.forward_freight + ship.rto_freight)
            if freight_total > ZERO:
                _post_balanced(
                    ledger,
                    posting_date=ship.dispatch_date or order.order_date,
                    purpose=f"Provisional Shiprocket Freight {order.order_id} ({ship.awb})",
                    entries=[
                        ("Logistics_Freight_Expense", freight_total),
                        ("Shiprocket_Wallet_Payable", -freight_total),
                    ],
                )
                freight_and_rto_charges_total = _q(freight_and_rto_charges_total + freight_total)

            if ship.weight_discrepancy_charge > ZERO:
                _post_balanced(
                    ledger,
                    posting_date=ship.dispatch_date or as_of_date,
                    purpose=f"Shiprocket Weight Discrepancy {order.order_id} ({ship.awb})",
                    entries=[
                        ("Courier_Weight_Dispute_Suspense", ship.weight_discrepancy_charge),
                        ("Shiprocket_Wallet_Payable", -ship.weight_discrepancy_charge),
                    ],
                )
                weight_discrepancy_total = _q(
                    weight_discrepancy_total + ship.weight_discrepancy_charge
                )
                exceptions.append(
                    ReconciliationException(
                        source="shiprocket",
                        code="SHIPROCKET_WEIGHT_DISCREPANCY",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=ship.weight_discrepancy_charge,
                        narration=(
                            f"Order {order.order_id} (AWB {ship.awb}) has a Rs "
                            f"{ship.weight_discrepancy_charge} Shiprocket weight discrepancy "
                            "deduction. Raise a weight dispute in Shiprocket before month close."
                        ),
                        metadata={"order_id": order.order_id, "awb": ship.awb},
                    )
                )

            # Guard against unexpected COD cash remitted on Prepaid, RTO, or Lost parcels.
            if ship.cod_remitted_amount > ZERO and (
                cod_part == ZERO
                or ship.status
                in {ShipmentStatus.RTO_DELIVERED, ShipmentStatus.RTO_IN_TRANSIT, ShipmentStatus.LOST}
            ):
                exceptions.append(
                    ReconciliationException(
                        source="shiprocket",
                        code="UNEXPECTED_COD_REMITTANCE",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=ship.cod_remitted_amount,
                        narration=(
                            f"Shiprocket shows Rs {ship.cod_remitted_amount} COD remitted on "
                            f"order {order.order_id} (AWB {ship.awb}), which is marked "
                            f"'{ship.status.value}' / {order.payment_mode.value}. Verify export."
                        ),
                        metadata={"order_id": order.order_id, "awb": ship.awb},
                    )
                )

            if ship.status == ShipmentStatus.RTO_DELIVERED:
                rto_orders += 1
                raw_ext_cn = order.external_credit_note_no.strip()
                if raw_ext_cn:
                    cn_no = sanitize_gst_invoice_number(raw_ext_cn)
                    cru_date_estimated = order.external_credit_note_date is None and ship.rto_delivered_date is None
                    raw_cn_date = order.external_credit_note_date or ship.rto_delivered_date or as_of_date
                    cn_date = max(raw_cn_date, order.external_invoice_date or order.order_date)
                else:
                    cru_date_estimated = ship.rto_delivered_date is None
                    raw_cn_date = ship.rto_delivered_date or as_of_date
                    cn_date = max(raw_cn_date, order.order_date)
                    cn_no, cn_date, cru_date_estimated = _resolve_cn_identity(
                        f"{key}|rto", cn_date, cru_date_estimated
                    )
                cn = CreditNote(
                    credit_note_no=cn_no,
                    invoice_number=legal_invoice_no,
                    credit_note_date=cn_date,
                    original_order_id=order.order_id,
                    awb=ship.awb,
                    buyer_state="" if buyer_state_missing else effective_buyer_state,
                    buyer_gstin=order.buyer_gstin,
                    reason="RTO Delivered — Section 34 CGST Act Sales Return",
                    supply_type=supply_type,
                    taxable_value=taxable_value,
                    cgst=cgst,
                    sgst=sgst,
                    igst=igst,
                    total_value=order.total,
                    hsn_code=order_hsn,
                    uqc=order_uqc,
                    quantity=order_qty,
                    tax_lines=(
                        ()
                        if tax_suspended
                        else _credit_note_tax_lines(breakdown_lines)
                    ),
                    date_is_estimated=cru_date_estimated,
                    export_kind=cn_export_kind,
                )
                credit_notes.append(cn)
                rto_credit_notes_total = _q(rto_credit_notes_total + order.total)
                credit_note_refund_liability = prepaid_part

                cn_entries: list[tuple[str, Decimal]] = [
                    ("Sales_Returns_RTO", taxable_value),
                ]
                if tax_suspended:
                    if suspense_tax > ZERO:
                        cn_entries.append(("Sales_Tax_Suspense", suspense_tax))
                else:
                    if cgst > ZERO:
                        cn_entries.append(("Output_CGST", cgst))
                    if sgst > ZERO:
                        cn_entries.append(("Output_SGST", sgst))
                    if igst > ZERO:
                        cn_entries.append(("Output_IGST", igst))
                if cod_part > ZERO:
                    cn_entries.append(("Shiprocket_COD_Clearing_Asset", -cod_part))
                if prepaid_part > ZERO:
                    cn_entries.append(("Customer_Refund_Payable", -prepaid_part))

                _post_balanced(
                    ledger,
                    posting_date=cn_date,
                    purpose=f"RTO Credit Note {cn_no} for {order.order_id}",
                    entries=cn_entries,
                )

            elif ship.status == ShipmentStatus.RTO_IN_TRANSIT:
                rto_orders += 1
                exceptions.append(
                    ReconciliationException(
                        source="shiprocket",
                        code="RTO_IN_TRANSIT_PENDING_RECEIPT",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=order.total,
                        narration=(
                            f"Order {order.order_id} (AWB {ship.awb}) is returning to warehouse "
                            "(not yet delivered back). Wait until stock reaches your warehouse "
                            "before issuing a Section 34 GST Credit Note."
                        ),
                        metadata={"order_id": order.order_id, "awb": ship.awb},
                    )
                )

            elif ship.status == ShipmentStatus.LOST:
                exceptions.append(
                    ReconciliationException(
                        source="shiprocket",
                        code="SHIPMENT_LOST_CLAIM_REQUIRED",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=order.total,
                        narration=(
                            f"Order {order.order_id} (AWB {ship.awb}) is marked LOST by courier. "
                            "File a Shiprocket lost-parcel claim and review GST reversal."
                        ),
                        metadata={"order_id": order.order_id, "awb": ship.awb},
                    )
                )

            else:
                delivered_or_dispatched_orders += 1
                if cod_part > ZERO:
                    cod_expected_total = _q(cod_expected_total + cod_part)
                    if ship.cod_remitted_amount > ZERO:
                        if not ship.remittance_utr:
                            exceptions.append(
                                ReconciliationException(
                                    source="shiprocket",
                                    code="COD_MISSING_UTR",
                                    severity=SafeEndState.NEEDS_REVIEW,
                                    bucket=TriageBucket.C,
                                    amount_diff=ship.cod_remitted_amount,
                                    narration=(
                                        f"COD payout of Rs {ship.cod_remitted_amount} for order "
                                        f"{order.order_id} has no bank UTR reference. Match it "
                                        "against your bank statement before closing the month."
                                    ),
                                    metadata={"order_id": order.order_id, "awb": ship.awb},
                                )
                            )
                        cod_diff = _q(cod_part - ship.cod_remitted_amount)
                        cod_entries: list[tuple[str, Decimal]] = [
                            ("Bank_Account", ship.cod_remitted_amount),
                        ]
                        if ZERO < abs(cod_diff) <= ROUNDING_TOLERANCE:
                            rounding_drift_total = _q(rounding_drift_total + abs(cod_diff))
                            cod_entries.append(("Rounding_Off", cod_diff))
                            cod_entries.append(("Shiprocket_COD_Clearing_Asset", -cod_part))
                        else:
                            cod_entries.append(
                                ("Shiprocket_COD_Clearing_Asset", -ship.cod_remitted_amount)
                            )
                            if cod_diff > ROUNDING_TOLERANCE:
                                cod_pending_total = _q(cod_pending_total + cod_diff)
                                exceptions.append(
                                    ReconciliationException(
                                        source="shiprocket",
                                        code="COD_SHORT_REMITTANCE",
                                        severity=SafeEndState.NEEDS_REVIEW,
                                        bucket=TriageBucket.C,
                                        amount_diff=cod_diff,
                                        narration=(
                                            f"Order {order.order_id} expected Rs {cod_part} COD "
                                            f"but Shiprocket only sent Rs {ship.cod_remitted_amount} "
                                            f"(Rs {cod_diff} short). Follow up with courier support."
                                        ),
                                        metadata={"order_id": order.order_id, "awb": ship.awb},
                                    )
                                )
                            elif cod_diff < -ROUNDING_TOLERANCE:
                                exceptions.append(
                                    ReconciliationException(
                                        source="shiprocket",
                                        code="COD_OVER_REMITTANCE",
                                        severity=SafeEndState.NEEDS_REVIEW,
                                        bucket=TriageBucket.C,
                                        amount_diff=-cod_diff,
                                        narration=(
                                            f"Order {order.order_id} COD payout Rs "
                                            f"{ship.cod_remitted_amount} exceeds expected Rs "
                                            f"{cod_part} by Rs {-cod_diff}. Check Shiprocket export."
                                        ),
                                        metadata={"order_id": order.order_id, "awb": ship.awb},
                                    )
                                )

                        _post_balanced(
                            ledger,
                            posting_date=ship.remittance_date or as_of_date,
                            purpose=(
                                f"Shiprocket COD Remittance {order.order_id} "
                                f"(UTR {ship.remittance_utr or 'MISSING'})"
                            ),
                            entries=cod_entries,
                        )
                        cod_remitted_total = _q(cod_remitted_total + ship.cod_remitted_amount)
                    else:
                        cod_pending_total = _q(cod_pending_total + cod_part)
                        if ship.status == ShipmentStatus.DELIVERED:
                            cod_msg = (
                                f"Order {order.order_id} (AWB {ship.awb}) was delivered, but "
                                f"Rs {cod_part} COD cash has not been paid out by Shiprocket yet."
                            )
                        else:
                            cod_msg = (
                                f"Order {order.order_id} (AWB {ship.awb}) is still in transit — "
                                f"Rs {cod_part} COD cash is expected after customer delivery."
                            )
                        exceptions.append(
                            ReconciliationException(
                                source="shiprocket",
                                code="COD_REMITTANCE_PENDING",
                                severity=SafeEndState.NEEDS_REVIEW,
                                bucket=TriageBucket.C,
                                amount_diff=cod_part,
                                narration=cod_msg,
                                metadata={"order_id": order.order_id, "awb": ship.awb},
                            )
                        )
        elif ship is None:
            if cod_part > ZERO:
                cod_expected_total = _q(cod_expected_total + cod_part)
                cod_pending_total = _q(cod_pending_total + cod_part)
            exceptions.append(
                ReconciliationException(
                    source="shiprocket",
                    code="ORDER_MISSING_SHIPMENT",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=order.total,
                    narration=(
                        f"Shopify order {order.order_id} (Rs {order.total}) has no matching "
                        "Shiprocket shipment record. Confirm if it shipped via another courier."
                    ),
                    metadata={"order_id": order.order_id},
                )
            )

        # 2b. Partial returns / partially_refunded orders -> proportional Sec 34 Credit Note.
        ship_blocks_partial = ship is not None and (
            bool(ship.date_parse_errors)
            or ship.status
            in {
                ShipmentStatus.RTO_DELIVERED,
                ShipmentStatus.RTO_IN_TRANSIT,
                ShipmentStatus.LOST,
            }
        )
        is_partial_return = (
            not ship_blocks_partial
            and (
                order.financial_status == "partially_refunded"
                or order.refunded_amount != ZERO
            )
        )
        if is_partial_return:
            valid_refund_rows = [
                rf
                for rf in order_settlements
                if rf.transaction_type == "refund"
                and not rf.date_parse_errors
                and _validate_refund_math(rf)
            ]
            latest_valid_refund_date: date | None = None
            valid_refund_gross = ZERO
            for rf in valid_refund_rows:
                valid_refund_gross = _q(valid_refund_gross + rf.gross_amount)
                if rf.settlement_date is not None and (
                    latest_valid_refund_date is None
                    or rf.settlement_date > latest_valid_refund_date
                ):
                    latest_valid_refund_date = rf.settlement_date

            partial_return_total = ZERO
            if order.refunded_amount < ZERO or order.refunded_amount > order.total:
                exceptions.append(
                    ReconciliationException(
                        source="shopify",
                        code="INVALID_PARTIAL_REFUND_AMOUNT",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=abs(order.refunded_amount),
                        narration=(
                            f"Order {order.order_id} has refunded amount Rs "
                            f"{order.refunded_amount}, which is outside valid range Rs 0.00 to "
                            f"Rs {order.total}. Fix the Shopify refund export before issuing a "
                            "Section 34 Credit Note."
                        ),
                        metadata={
                            "order_id": order.order_id,
                            "refunded_amount": str(order.refunded_amount),
                            "order_total": str(order.total),
                        },
                    )
                )
            elif order.refunded_amount > ZERO:
                partial_return_total = _q(order.refunded_amount)
            elif valid_refund_gross > order.total:
                exceptions.append(
                    ReconciliationException(
                        source="razorpay",
                        code="INVALID_PARTIAL_REFUND_AMOUNT",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=valid_refund_gross,
                        narration=(
                            f"Order {order.order_id} has Razorpay refunds totaling Rs "
                            f"{valid_refund_gross}, exceeding order total Rs {order.total}. "
                            "Fix the refund entries before issuing a Credit Note."
                        ),
                        metadata={
                            "order_id": order.order_id,
                            "razorpay_refunds": str(valid_refund_gross),
                            "order_total": str(order.total),
                        },
                    )
                )
            elif valid_refund_gross > ZERO:
                partial_return_total = _q(valid_refund_gross)
            else:
                exceptions.append(
                    ReconciliationException(
                        source="shopify",
                        code="PARTIAL_REFUND_AMOUNT_UNKNOWN",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=order.total,
                        narration=(
                            f"Order {order.order_id} is marked partially_refunded, but neither "
                            "Shopify's Refunded Amount column nor Razorpay refund rows show "
                            "how much was refunded. Add the refund amount before issuing a "
                            "Section 34 Credit Note."
                        ),
                        metadata={"order_id": order.order_id},
                    )
                )

            if partial_return_total > ZERO:
                raw_cn_tax = _q((order.taxes * partial_return_total) / order.total)
                cn_suspense_tax = ZERO
                cn_tax_lines: tuple[CreditNoteTaxLine, ...] = ()
                cn_quantity = _q(order_qty * partial_return_total / order.total)
                refund_item_key = " ".join(order.refund_item.split()).upper()
                by_parts = (
                    not tax_suspended and refund_item_key != "*" and _rates_differ(order)
                )
                part_lines: list[CreditNoteTaxLine] = []
                if by_parts:
                    parts = refund_parts(order, partial_return_total, sku_overrides)
                    if parts is not None:
                        part_lines = _credit_note_lines_for_parts(
                            order,
                            parts,
                            breakdown_lines,
                            sku_overrides,
                            supply_is_intra=supply_type == TaxSupplyType.INTRA_STATE,
                        )
                        by_parts = bool(part_lines)
                if (
                    not refund_item_key
                    and not by_parts
                    and len(order.lines) == 1
                    and len(breakdown_lines) > 1
                    and partial_return_total
                    <= order_line_value_with_tax(order, 0, sku_overrides)
                ):
                    refund_item_key = product_key(order.lines[0].sku, order.lines[0].title)
                special_refund_line: CreditNoteTaxLine | None = None
                if refund_item_key and refund_item_key != "*" and not by_parts:
                    matched_idx = next(
                        (
                            idx
                            for idx, ln in enumerate(order.lines)
                            if product_key(ln.sku, ln.title) == refund_item_key
                        ),
                        None,
                    )
                    if matched_idx is not None:
                        line_tax_inclusive = _is_tax_inclusive(order)
                        line_grosses, _fb = _order_line_grosses(
                            order, tax_inclusive=line_tax_inclusive
                        )
                        target_line = order.lines[matched_idx]
                        target_gross = (
                            max(ZERO, _q(line_grosses[matched_idx]))
                            if matched_idx < len(line_grosses)
                            else ZERO
                        )
                        target_rate, target_entry, target_display = (
                            _resolve_line_rate_for_outward(
                                target_line,
                                order,
                                sku_overrides,
                                gross=target_gross,
                                tax_inclusive=line_tax_inclusive,
                            )
                        )
                        if target_rate is not None:
                            target_rate_pct = (
                                target_rate * HUNDRED
                            ).quantize(PAISE, rounding=ROUND_HALF_UP)
                            if target_rate_pct in VALID_GST_RATE_SLABS:
                                is_intra_special = (
                                    supply_type == TaxSupplyType.INTRA_STATE
                                )
                                s_taxable, s_cgst, s_sgst, s_igst = (
                                    _split_partial_refund_share(
                                        partial_return_total,
                                        target_rate,
                                        supply_is_intra=is_intra_special,
                                    )
                                )
                                target_qty = (
                                    target_line.quantity
                                    if target_line.quantity > ZERO
                                    else ONE
                                )
                                s_qty = (
                                    _q(target_qty * partial_return_total / target_gross)
                                    if target_gross > ZERO
                                    else ZERO
                                )
                                if partial_return_total > order_line_value_with_tax(
                                    order, matched_idx, sku_overrides
                                ):
                                    s_qty = target_qty  # The rest is shipping.
                                special_refund_line = CreditNoteTaxLine(
                                    gst_rate_pct=target_rate_pct,
                                    hsn_code=(
                                        target_display
                                        or target_line.hsn_code.strip()
                                        or order_hsn
                                        or (
                                            target_entry.code
                                            if target_entry is not None
                                            else ""
                                        )
                                    ),
                                    uqc=(
                                        (target_entry.uqc if target_entry is not None else "")
                                        or order_uqc
                                        or "PCS"
                                    ),
                                    quantity=s_qty,
                                    taxable_value=s_taxable,
                                    cgst=s_cgst,
                                    sgst=s_sgst,
                                    igst=s_igst,
                                )
                if tax_suspended:
                    cn_cgst = ZERO
                    cn_sgst = ZERO
                    cn_igst = ZERO
                    cn_suspense_tax = raw_cn_tax
                    cn_taxable = _q(partial_return_total - raw_cn_tax)
                    cn_supply_type = supply_type
                    cn_buyer_state = "" if buyer_state_missing else effective_buyer_state
                elif part_lines:
                    cn_tax_lines = tuple(part_lines)
                    cn_supply_type = supply_type
                    cn_buyer_state = effective_buyer_state
                    cn_taxable = _q(sum((line.taxable_value for line in part_lines), ZERO))
                    cn_cgst = _q(sum((line.cgst for line in part_lines), ZERO))
                    cn_sgst = _q(sum((line.sgst for line in part_lines), ZERO))
                    cn_igst = _q(sum((line.igst for line in part_lines), ZERO))
                    cn_quantity = _q(sum((line.quantity for line in part_lines), ZERO))
                elif special_refund_line is not None:
                    cn_tax_lines = (special_refund_line,)
                    cn_supply_type = supply_type
                    cn_buyer_state = effective_buyer_state
                    cn_taxable = special_refund_line.taxable_value
                    cn_cgst = special_refund_line.cgst
                    cn_sgst = special_refund_line.sgst
                    cn_igst = special_refund_line.igst
                    cn_quantity = special_refund_line.quantity
                elif len(breakdown_lines) > 1:
                    line_values = [
                        _q(
                            bl.taxable_value + bl.cgst + bl.sgst + bl.igst
                        )
                        for bl in breakdown_lines
                    ]
                    total_line_value = _q(sum(line_values, ZERO))
                    shares: list[Decimal] = []
                    for value in line_values:
                        if total_line_value > ZERO:
                            shares.append(
                                _q(partial_return_total * value / total_line_value)
                            )
                        else:
                            shares.append(
                                _q(
                                    partial_return_total
                                    / Decimal(len(breakdown_lines))
                                )
                            )
                    residual_share = _q(
                        partial_return_total - _q(sum(shares, ZERO))
                    )
                    if residual_share != ZERO:
                        principal_idx = max(
                            range(len(breakdown_lines)),
                            key=lambda idx: (line_values[idx], idx),
                        )
                        shares[principal_idx] = _q(
                            shares[principal_idx] + residual_share
                        )
                    is_intra_order = supply_type == TaxSupplyType.INTRA_STATE
                    built_lines: list[CreditNoteTaxLine] = []
                    cn_taxable = ZERO
                    cn_cgst = ZERO
                    cn_sgst = ZERO
                    cn_igst = ZERO
                    cn_quantity = ZERO
                    for bl, share, value in zip(
                        breakdown_lines, shares, line_values, strict=True
                    ):
                        rate_pct = (
                            bl.gst_rate_pct
                            if bl.gst_rate_pct is not None
                            else ZERO
                        )
                        t_taxable, t_cgst, t_sgst, t_igst = (
                            _split_partial_refund_share(
                                share,
                                rate_pct / HUNDRED,
                                supply_is_intra=is_intra_order,
                            )
                        )
                        if value > ZERO:
                            t_qty = _q(Decimal(bl.quantity) * share / value)
                        else:
                            t_qty = ZERO
                        built_lines.append(
                            CreditNoteTaxLine(
                                gst_rate_pct=rate_pct,
                                hsn_code=bl.hsn_code or order_hsn,
                                uqc=bl.uqc or order_uqc or "PCS",
                                quantity=t_qty,
                                taxable_value=t_taxable,
                                cgst=t_cgst,
                                sgst=t_sgst,
                                igst=t_igst,
                            )
                        )
                        cn_taxable = _q(cn_taxable + t_taxable)
                        cn_cgst = _q(cn_cgst + t_cgst)
                        cn_sgst = _q(cn_sgst + t_sgst)
                        cn_igst = _q(cn_igst + t_igst)
                        cn_quantity = _q(cn_quantity + t_qty)
                    cn_tax_lines = tuple(built_lines)
                    cn_supply_type = supply_type
                    cn_buyer_state = effective_buyer_state
                    # Name the rates of the products, never the rate of shipping.
                    line_rates = [line.tax_rate_pct for line in order.lines]
                    product_rates = {rate for rate in line_rates if rate is not None}
                    if None in line_rates or len(product_rates) < 2:
                        product_rates = {
                            bl.gst_rate_pct if bl.gst_rate_pct is not None else ZERO
                            for bl in breakdown_lines
                        }
                    unique_rate_texts = sorted(
                        {_plain_rate(rate) for rate in product_rates},
                        key=lambda text: Decimal(text),
                    )
                    if len(unique_rate_texts) >= 2 and refund_item_key != "*":
                        if len(unique_rate_texts) == 2:
                            rates_text = (
                                f"{unique_rate_texts[0]}% and {unique_rate_texts[1]}%"
                            )
                        else:
                            rates_text = (
                                ", ".join(
                                    f"{text}%"
                                    for text in unique_rate_texts[:-1]
                                )
                                + f" and {unique_rate_texts[-1]}%"
                            )
                        across_text = (
                            "both"
                            if len(built_lines) == 2
                            else f"all {len(built_lines)} lines"
                        )
                        exceptions.append(
                            ReconciliationException(
                                source="shopify",
                                code="MIXED_RATE_REFUND_SPLIT",
                                severity=SafeEndState.NEEDS_REVIEW,
                                bucket=TriageBucket.C,
                                amount_diff=_q(partial_return_total),
                                narration=(
                                    f"Order {order.order_id} had items at {rates_text} GST "
                                    f"and Rs {_q(partial_return_total)} was refunded. Lemon "
                                    f"shared it across {across_text}. Check which item came "
                                    "back."
                                ),
                                metadata={
                                    "order_id": order.order_id,
                                    "refunded_amount": str(_q(partial_return_total)),
                                    "rates": unique_rate_texts,
                                },
                            )
                        )
                else:
                    (
                        cn_supply_type,
                        cn_taxable,
                        cn_cgst,
                        cn_sgst,
                        cn_igst,
                    ) = _split_gst_and_taxable(
                        order_total=partial_return_total,
                        raw_tax=raw_cn_tax,
                        seller_code=effective_seller,
                        buyer_code=effective_buyer_state,
                    )
                    cn_buyer_state = effective_buyer_state
                    if len(breakdown_lines) == 1:
                        only_breakdown = breakdown_lines[0]
                        cn_tax_lines = (
                            CreditNoteTaxLine(
                                gst_rate_pct=(
                                    only_breakdown.gst_rate_pct
                                    if only_breakdown.gst_rate_pct is not None
                                    else ZERO
                                ),
                                hsn_code=only_breakdown.hsn_code or order_hsn,
                                uqc=only_breakdown.uqc or order_uqc or "PCS",
                                quantity=cn_quantity,
                                taxable_value=cn_taxable,
                                cgst=cn_cgst,
                                sgst=cn_sgst,
                                igst=cn_igst,
                            ),
                        )

                raw_ext_cn = order.external_credit_note_no.strip()
                if raw_ext_cn:
                    cn_no = sanitize_gst_invoice_number(raw_ext_cn)
                    cn_date_estimated = order.external_credit_note_date is None and latest_valid_refund_date is None
                    cn_date = max(
                        order.external_credit_note_date or latest_valid_refund_date or as_of_date,
                        order.external_invoice_date or order.order_date,
                    )
                else:
                    cn_date = max(latest_valid_refund_date or as_of_date, order.order_date)
                    cn_no, cn_date, cn_date_estimated = _resolve_cn_identity(
                        f"{key}|refund",
                        cn_date,
                        latest_valid_refund_date is None,
                    )
                cn = CreditNote(
                    credit_note_no=cn_no,
                    invoice_number=legal_invoice_no,
                    credit_note_date=cn_date,
                    original_order_id=order.order_id,
                    awb=ship.awb if ship is not None else "",
                    buyer_state=cn_buyer_state,
                    buyer_gstin=order.buyer_gstin,
                    reason="Partial Return / Refund — Section 34 CGST Act Credit Note",
                    supply_type=cn_supply_type,
                    taxable_value=cn_taxable,
                    cgst=cn_cgst,
                    sgst=cn_sgst,
                    igst=cn_igst,
                    total_value=partial_return_total,
                    hsn_code=order_hsn,
                    uqc=order_uqc,
                    quantity=cn_quantity,
                    tax_lines=cn_tax_lines,
                    date_is_estimated=cn_date_estimated,
                    export_kind=cn_export_kind,
                )
                credit_notes.append(cn)
                rto_credit_notes_total = _q(rto_credit_notes_total + partial_return_total)
                credit_note_refund_liability = partial_return_total

                partial_cn_entries: list[tuple[str, Decimal]] = [
                    ("Sales_Returns_RTO", cn_taxable),
                ]
                if tax_suspended:
                    if cn_suspense_tax > ZERO:
                        partial_cn_entries.append(("Sales_Tax_Suspense", cn_suspense_tax))
                else:
                    if cn_cgst > ZERO:
                        partial_cn_entries.append(("Output_CGST", cn_cgst))
                    if cn_sgst > ZERO:
                        partial_cn_entries.append(("Output_SGST", cn_sgst))
                    if cn_igst > ZERO:
                        partial_cn_entries.append(("Output_IGST", cn_igst))
                partial_cn_entries.append(("Customer_Refund_Payable", -partial_return_total))
                _post_balanced(
                    ledger,
                    posting_date=cn_date,
                    purpose=f"Partial Return Credit Note {cn_no} for {order.order_id}",
                    entries=partial_cn_entries,
                )

        # 3. Reconcile Razorpay payments, refunds, and unexpected transaction types.
        payment_rows = [
            s
            for s in order_settlements
            if s.transaction_type == "payment" and not s.date_parse_errors
        ]
        refund_rows = [
            s
            for s in order_settlements
            if s.transaction_type == "refund" and not s.date_parse_errors
        ]
        other_rows = [
            s
            for s in order_settlements
            if s.transaction_type not in {"payment", "refund"}
            and not s.date_parse_errors
        ]

        for other in other_rows:
            exceptions.append(
                ReconciliationException(
                    source="razorpay",
                    code="RAZORPAY_UNHANDLED_TX_TYPE",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=abs(_q(other.net_credit or other.gross_amount)),
                    narration=(
                        f"Order {order.order_id} has a Razorpay '{other.transaction_type}' "
                        f"entry ({other.entity_id}) that requires manual CA/founder review."
                    ),
                    metadata={"order_id": order.order_id, "entity_id": other.entity_id},
                )
            )

        if prepaid_part == ZERO and payment_rows:
            for st in payment_rows:
                exceptions.append(
                    ReconciliationException(
                        source="razorpay",
                        code="COD_ORDER_HAS_RAZORPAY_PAYMENT",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=st.gross_amount,
                        narration=(
                            f"Order {order.order_id} is marked COD in Shopify, yet Razorpay "
                            f"settled Rs {st.gross_amount} ({st.entity_id}). Check payment mode "
                            "so cash is not double-counted or dropped."
                        ),
                        metadata={"order_id": order.order_id, "entity_id": st.entity_id},
                    )
                )

        if prepaid_part > ZERO:
            if not payment_rows:
                exceptions.append(
                    ReconciliationException(
                        source="razorpay",
                        code="PREPAID_UNSETTLED",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=prepaid_part,
                        narration=(
                            f"Prepaid order {order.order_id} (Rs {prepaid_part}) has no "
                            "matching Razorpay bank settlement yet."
                        ),
                        metadata={"order_id": order.order_id},
                    )
                )
            else:
                settled_gross_sum = ZERO
                for st in payment_rows:
                    expected_net = _q(st.gross_amount - st.gateway_fee - st.gateway_tax)
                    if expected_net != _q(st.net_credit):
                        exceptions.append(
                            ReconciliationException(
                                source="razorpay",
                                code="RAZORPAY_SETTLEMENT_MATH_ERROR",
                                severity=SafeEndState.NEEDS_REVIEW,
                                bucket=TriageBucket.C,
                                amount_diff=_q(expected_net - st.net_credit),
                                narration=(
                                    f"Razorpay settlement {st.entity_id} for {order.order_id} "
                                    f"fails math: gross Rs {st.gross_amount} - fee Rs "
                                    f"{st.gateway_fee} - tax Rs {st.gateway_tax} != net Rs "
                                    f"{st.net_credit}."
                                ),
                                metadata={"order_id": order.order_id, "entity_id": st.entity_id},
                            )
                        )
                        continue

                    if not st.settlement_utr:
                        exceptions.append(
                            ReconciliationException(
                                source="razorpay",
                                code="RAZORPAY_MISSING_UTR",
                                severity=SafeEndState.NEEDS_REVIEW,
                                bucket=TriageBucket.C,
                                amount_diff=st.net_credit,
                                narration=(
                                    f"Razorpay payment {st.entity_id} for order {order.order_id} "
                                    "is missing a bank UTR reference."
                                ),
                                metadata={"order_id": order.order_id, "entity_id": st.entity_id},
                            )
                        )

                    settled_gross_sum = _q(settled_gross_sum + st.gross_amount)
                    prepaid_settled_net_total = _q(prepaid_settled_net_total + st.net_credit)
                    gateway_fees_total = _q(gateway_fees_total + st.gateway_fee)
                    gateway_gst_itc_total = _q(gateway_gst_itc_total + st.gateway_tax)

                    _post_balanced(
                        ledger,
                        posting_date=st.settlement_date or as_of_date,
                        purpose=(
                            f"Razorpay Settlement {st.entity_id} for {order.order_id} "
                            f"(UTR {st.settlement_utr or 'MISSING'})"
                        ),
                        entries=[
                            ("Bank_Account", st.net_credit),
                            ("Payment_Gateway_Fee_Expense", st.gateway_fee),
                            ("Input_GST_ITC_Services", st.gateway_tax),
                            ("Razorpay_Clearing_Asset", -st.gross_amount),
                        ],
                    )

                gross_diff = _q(prepaid_part - settled_gross_sum)
                if ZERO < abs(gross_diff) <= ROUNDING_TOLERANCE:
                    rounding_drift_total = _q(rounding_drift_total + abs(gross_diff))
                    _post_balanced(
                        ledger,
                        posting_date=as_of_date,
                        purpose=f"Razorpay Rounding Adjustment {order.order_id}",
                        entries=[
                            ("Rounding_Off", gross_diff),
                            ("Razorpay_Clearing_Asset", -gross_diff),
                        ],
                    )
                elif abs(gross_diff) > ROUNDING_TOLERANCE:
                    exceptions.append(
                        ReconciliationException(
                            source="razorpay",
                            code="RAZORPAY_AMOUNT_MISMATCH",
                            severity=SafeEndState.NEEDS_REVIEW,
                            bucket=TriageBucket.C,
                            amount_diff=gross_diff,
                            narration=(
                                f"Prepaid order {order.order_id} expected Rs {prepaid_part} "
                                f"gross on Razorpay, received Rs {settled_gross_sum} "
                                f"(diff Rs {gross_diff})."
                            ),
                            metadata={"order_id": order.order_id},
                        )
                    )

        # Reconcile Razorpay refunds strictly against Credit Note refund liability.
        refunded_gross_total = ZERO
        for rf in refund_rows:
            if not _validate_refund_math(rf):
                exceptions.append(
                    ReconciliationException(
                        source="razorpay",
                        code="RAZORPAY_REFUND_MATH_ERROR",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=abs(_q(rf.net_credit)),
                        narration=(
                            f"Razorpay refund {rf.entity_id} for order {order.order_id} fails "
                            f"math: gross Rs {rf.gross_amount} + fee Rs {rf.gateway_fee} + "
                            f"tax Rs {rf.gateway_tax} != bank debit Rs {abs(_q(rf.net_credit))}."
                        ),
                        metadata={"order_id": order.order_id, "entity_id": rf.entity_id},
                    )
                )
                continue

            if not rf.settlement_utr:
                exceptions.append(
                    ReconciliationException(
                        source="razorpay",
                        code="RAZORPAY_REFUND_MISSING_UTR",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=rf.gross_amount,
                        narration=(
                            f"Razorpay refund {rf.entity_id} (Rs {rf.gross_amount}) for order "
                            f"{order.order_id} has no bank UTR reference."
                        ),
                        metadata={"order_id": order.order_id, "entity_id": rf.entity_id},
                    )
                )

            if credit_note_refund_liability == ZERO:
                exceptions.append(
                    ReconciliationException(
                        source="razorpay",
                        code="REFUND_WITHOUT_CREDIT_NOTE",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=rf.gross_amount,
                        narration=(
                            f"Razorpay refunded Rs {rf.gross_amount} ({rf.entity_id}) on order "
                            f"{order.order_id}, but no RTO Credit Note exists yet. Issue a "
                            "GST Credit Note if goods were returned or approve as non-GST goodwill refund."
                        ),
                        metadata={"order_id": order.order_id, "entity_id": rf.entity_id},
                    )
                )
                continue

            refunded_gross_total = _q(refunded_gross_total + rf.gross_amount)
            gateway_fees_total = _q(gateway_fees_total + rf.gateway_fee)
            gateway_gst_itc_total = _q(gateway_gst_itc_total + rf.gateway_tax)
            _post_balanced(
                ledger,
                posting_date=rf.settlement_date or as_of_date,
                purpose=(
                    f"Razorpay Customer Refund {rf.entity_id} for {order.order_id} "
                    f"(UTR {rf.settlement_utr or 'MISSING'})"
                ),
                entries=[
                    ("Customer_Refund_Payable", rf.gross_amount),
                    ("Payment_Gateway_Fee_Expense", rf.gateway_fee),
                    ("Input_GST_ITC_Services", rf.gateway_tax),
                    ("Bank_Account", -abs(_q(rf.net_credit))),
                ],
            )

        if credit_note_refund_liability > ZERO:
            refund_gap = _q(credit_note_refund_liability - refunded_gross_total)
            if refund_gap > ROUNDING_TOLERANCE:
                exceptions.append(
                    ReconciliationException(
                        source="razorpay",
                        code="PREPAID_RTO_REFUND_PENDING",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=refund_gap,
                        narration=(
                            f"The customer of order {order.order_id} gets Rs {refund_gap} back, "
                            "but your Razorpay file does not show that refund yet."
                        ),
                        metadata={"order_id": order.order_id},
                    )
                )
            elif refund_gap < -ROUNDING_TOLERANCE:
                exceptions.append(
                    ReconciliationException(
                        source="razorpay",
                        code="REFUND_AMOUNT_MISMATCH",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=-refund_gap,
                        narration=(
                            f"Order {order.order_id} refunded Rs {refunded_gross_total} on "
                            f"Razorpay, exceeding prepaid credit note Rs {credit_note_refund_liability} "
                            f"by Rs {-refund_gap}."
                        ),
                        metadata={"order_id": order.order_id},
                    )
                )

    # 4. Flag orphan Shiprocket shipments or Razorpay settlements not found in Shopify orders.
    for key, ship in shipment_by_order.items():
        if key not in known_order_keys:
            exceptions.append(
                ReconciliationException(
                    source="shiprocket",
                    code="UNMATCHED_SHIPROCKET_SHIPMENT",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=ship.order_amount,
                    narration=(
                        f"Shiprocket shipment {ship.awb} (order {ship.order_id}) has no "
                        "matching order in your Shopify export."
                    ),
                    metadata={"order_id": ship.order_id, "awb": ship.awb},
                )
            )

    for st, match in unmatched_settlements:
        if match.candidate_keys:
            exceptions.append(
                ReconciliationException(
                    source="razorpay",
                    code="PAYMENT_MATCHES_SEVERAL_ORDERS",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=st.gross_amount,
                    narration=(
                        f"Razorpay payment {st.entity_id} (Rs {st.gross_amount}) fits more "
                        f"than one order ({', '.join(match.candidate_keys)}). Check which "
                        "order it belongs to."
                    ),
                    metadata={
                        "entity_id": st.entity_id,
                        "candidate_order_ids": list(match.candidate_keys),
                    },
                )
            )
        else:
            exceptions.append(
                ReconciliationException(
                    source="razorpay",
                    code="UNMATCHED_RAZORPAY_SETTLEMENT",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=st.gross_amount,
                    narration=(
                        f"Razorpay entry {st.entity_id} (order {st.order_id}, "
                        f"Rs {st.gross_amount}) has no matching order in your Shopify export."
                    ),
                    metadata={"order_id": st.order_id, "entity_id": st.entity_id},
                )
            )

    # 5. Compute overall SafeEndState (strict fail-closed hierarchy).
    if any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exceptions):
        overall_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif exceptions:
        overall_state = SafeEndState.NEEDS_REVIEW
    else:
        overall_state = SafeEndState.AUTO_VERIFIED

    return SalesReconSummary(
        safe_end_state=overall_state,
        total_orders=len(orders),
        prepaid_orders=prepaid_orders,
        cod_orders=cod_orders,
        delivered_or_dispatched_orders=delivered_or_dispatched_orders,
        rto_orders=rto_orders,
        cancelled_or_unshipped_orders=cancelled_or_unshipped_orders,
        gross_sales_total=gross_sales_total,
        rto_credit_notes_total=rto_credit_notes_total,
        net_gst_sales_total=_q(gross_sales_total - rto_credit_notes_total),
        prepaid_expected_total=prepaid_expected_total,
        prepaid_settled_net_total=prepaid_settled_net_total,
        gateway_fees_total=gateway_fees_total,
        gateway_gst_itc_total=gateway_gst_itc_total,
        cod_expected_total=cod_expected_total,
        cod_remitted_total=cod_remitted_total,
        cod_pending_total=cod_pending_total,
        freight_and_rto_charges_total=freight_and_rto_charges_total,
        weight_discrepancy_total=weight_discrepancy_total,
        rounding_drift_total=rounding_drift_total,
        credit_notes=tuple(credit_notes),
        outward_lines=tuple(outward_supply_lines),
        exceptions=tuple(exceptions),
        vouchers_posted=len(ledger.vouchers),
        trial_balance=ledger.trial_balance(),
    )
