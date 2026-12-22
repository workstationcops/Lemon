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
from typing import Any

from src.engine.gst import (
    GST_STATE_PREFIX_MAP,
    THRESHOLD_RATE_RULES,
    _normalize_gst_state,
    lookup_hsn,
)
from src.engine.ledger import Ledger
from src.engine.payment_match import OrderReferenceIndex, SettlementMatch
from src.ingest.shopify_csv import INDIAN_STATE_CODES
from src.schema import (
    CreditNote,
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
)

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
TWO = Decimal("2")
ONE = Decimal("1")
ROUNDING_TOLERANCE = Decimal("0.05")
HUNDRED = Decimal("100")
VALID_GST_RATE_SLABS: frozenset[Decimal] = frozenset(
    {
        Decimal("0"),
        Decimal("5"),
        Decimal("12"),
        Decimal("18"),
        Decimal("28"),
        Decimal("40"),
    }
)
_LEGAL_INVOICE_RE = re.compile(r"^[A-Za-z0-9/-]{1,16}$")

VALID_CANONICAL_STATES = set(INDIAN_STATE_CODES.values())
CANCELLED_FINANCIAL_STATUSES = {"voided"}
CANCELLED_FULFILLMENT_STATUSES = {"cancelled", "canceled"}
STATE_CODE_TO_GST_PREFIX: dict[str, str] = {
    code: prefix for prefix, (code, _name) in GST_STATE_PREFIX_MAP.items() if prefix != "28"
}


def _q(amount: Decimal) -> Decimal:
    return amount.quantize(PAISE, rounding=ROUND_HALF_UP)


def _norm_id(raw_id: str) -> str:
    return raw_id.strip().lstrip("#").strip().upper()


def sanitize_gst_invoice_number(raw: str) -> str:
    """Normalize a document number to GSTN-legal ``^[A-Za-z0-9/-]{1,16}$`` deterministically."""
    original = raw or ""
    text = original.strip().lstrip("#").strip()
    cleaned = re.sub(r"[^A-Za-z0-9/-]+", "-", text)
    cleaned = re.sub(r"-+", "-", cleaned).strip("-/")
    if cleaned and cleaned.isdigit():
        cleaned = f"INV-{cleaned}"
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


def _resolve_line_hsn_rate_source(
    line: ShopifyOrderLine,
    order: ShopifyOrder,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None,
) -> tuple[HSNEntry | None, Decimal | None, str]:
    """Return (HSNEntry | None, custom_rate | None, hsn_code_display)."""
    sku_norm = line.sku.strip().upper()
    if sku_norm and sku_overrides:
        override = sku_overrides.get(sku_norm)
        if override is None:
            for key, candidate in sku_overrides.items():
                if key.strip().upper() == sku_norm:
                    override = candidate
                    break
        if override is not None:
            eff_from = override.effective_from
            eff_to = override.effective_to
            active = (eff_from is None or order.order_date >= eff_from) and (
                eff_to is None or order.order_date <= eff_to
            )
            if active:
                override_hsn = override.hsn_code.strip()
                entry = (
                    lookup_hsn(override_hsn, supply_date=order.order_date)
                    if override_hsn
                    else None
                )
                if override.custom_gst_rate is not None:
                    return entry, override.custom_gst_rate, override_hsn or (
                        entry.code if entry is not None else ""
                    )
                if entry is not None:
                    return entry, None, entry.code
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
                fallback = _q(order.subtotal)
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
        expected_goods_base = (
            _q(order.total - order.shipping)
            if tax_inclusive
            else _q(order.total - order.shipping - order.taxes)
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
    return line_grosses, fallback_flags


def _single_order_tax_line_rate(order: ShopifyOrder) -> Decimal | None:
    """Return one unambiguous Shopify tax-line fractional rate, else None."""
    distinct: set[Decimal] = set()
    for tax_line in order.tax_lines:
        if tax_line.rate_pct is not None and tax_line.rate_pct >= ZERO:
            distinct.add(
                (tax_line.rate_pct / HUNDRED).quantize(
                    Decimal("0.0001"), rounding=ROUND_HALF_UP
                )
            )
    if len(distinct) == 1:
        return next(iter(distinct))
    return None


def _rate_from_tax_lines_for_line(
    order: ShopifyOrder,
    gross: Decimal,
    *,
    tax_inclusive: bool,
) -> Decimal | None:
    """Match a line's gross to a unique Shopify tax-line rate by expected tax amount."""
    matches: set[Decimal] = set()
    for tax_line in order.tax_lines:
        if tax_line.rate_pct is None or tax_line.rate_pct < ZERO:
            continue
        rate = (tax_line.rate_pct / HUNDRED).quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        )
        if tax_inclusive:
            expected_tax = _q(gross - _q(gross / (ONE + rate)))
        else:
            expected_tax = _q(gross * rate)
        if abs(expected_tax - _q(tax_line.amount)) <= ROUNDING_TOLERANCE:
            matches.add(rate)
    if len(matches) == 1:
        return next(iter(matches))
    return None


def _resolve_line_rate_for_outward(
    line: ShopifyOrderLine,
    order: ShopifyOrder,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None,
    *,
    gross: Decimal,
    tax_inclusive: bool,
) -> tuple[Decimal | None, HSNEntry | None, str]:
    """Resolve a single order line's exact fractional GST rate and HSN display."""
    entry, custom_rate, hsn_display = _resolve_line_hsn_rate_source(
        line, order, sku_overrides
    )
    display = hsn_display or line.hsn_code.strip() or (entry.code if entry is not None else "")
    if custom_rate is not None:
        return custom_rate, entry, display
    if line.tax_rate_pct is not None:
        return (
            (line.tax_rate_pct / HUNDRED).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP),
            entry,
            display,
        )
    if entry is not None:
        qty = line.quantity if line.quantity > ZERO else ONE
        if entry.rate_rule in THRESHOLD_RATE_RULES:
            if tax_inclusive:
                unit_paid = gross / qty
                max_low_inclusive = _q(entry.threshold_pretax * (ONE + entry.low_rate))
                rate = entry.low_rate if unit_paid <= max_low_inclusive else entry.high_rate
            else:
                unit_pretax = gross / qty
                rate = (
                    entry.low_rate
                    if unit_pretax <= entry.threshold_pretax
                    else entry.high_rate
                )
        else:
            rate = entry.flat_rate
        return rate, entry, display
    matched_rate = _rate_from_tax_lines_for_line(
        order, gross, tax_inclusive=tax_inclusive
    )
    if matched_rate is not None:
        return matched_rate, None, display
    fallback_rate = _single_order_tax_line_rate(order)
    if fallback_rate is not None:
        return fallback_rate, None, display
    return None, None, display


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
            f"Order {order.order_id} implies GST rate {rate_pct}% which is not a valid Indian "
            "GST slab (0, 5, 12, 18, 28, or 40%). Tax of Rs "
            f"{_q(order.taxes)} is quarantined in Sales_Tax_Suspense and not emitted to "
            "GSTR-1/GSTR-3B until the line-item tax rates are fixed."
        ),
        metadata={
            "order_id": order.order_id,
            "implied_rate_pct": str(rate_pct),
            "valid_slabs": [str(slab) for slab in sorted(VALID_GST_RATE_SLABS)],
            "collected_tax": str(_q(order.taxes)),
        },
    )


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
) -> tuple[list[GSPOutwardSupplyLine], ReconciliationException | None]:
    """Emit one outward GST line per distinct valid GST rate slab for an order."""
    tax_inclusive = _is_tax_inclusive(order)
    groups: dict[Decimal, dict[str, Any]] = {}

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
            bucket = groups.setdefault(
                rate,
                {
                    "taxable": ZERO,
                    "tax": ZERO,
                    "gross": ZERO,
                    "qty": ZERO,
                    "hsn": "",
                    "uqc": "",
                },
            )
            bucket["taxable"] = _q(Decimal(bucket["taxable"]) + taxable)
            bucket["tax"] = _q(Decimal(bucket["tax"]) + line_tax)
            bucket["gross"] = _q(Decimal(bucket["gross"]) + gross)
            bucket["qty"] = _q(Decimal(bucket["qty"]) + qty)
            if not str(bucket["hsn"]) and display:
                bucket["hsn"] = display
            if not str(bucket["uqc"]) and entry is not None and entry.uqc.strip():
                bucket["uqc"] = entry.uqc.strip().upper()
        if unresolved:
            groups = {}

    if groups and order.shipping > ZERO:
        principal_key = max(
            groups,
            key=lambda r: (Decimal(groups[r]["gross"]), -r),
        )
        principal_bucket = groups[principal_key]
        if tax_inclusive:
            ship_taxable = _q(order.shipping / (ONE + principal_key))
            ship_tax = _q(order.shipping - ship_taxable)
        else:
            ship_taxable = _q(order.shipping)
            ship_tax = _q(order.shipping * principal_key)
        principal_bucket["taxable"] = _q(
            Decimal(principal_bucket["taxable"]) + ship_taxable
        )
        principal_bucket["tax"] = _q(Decimal(principal_bucket["tax"]) + ship_tax)
        principal_bucket["gross"] = _q(
            Decimal(principal_bucket["gross"]) + order.shipping
        )

    order_tax_heads_total = _q(order_cgst + order_sgst + order_igst)

    if not groups:
        if order_taxable_value <= ZERO:
            if order.taxes > ZERO:
                implied_pct = Decimal("0.00")
                return [], _illegal_slab_exception(order, implied_pct)
            implied_pct = Decimal("0.00")
        else:
            implied_pct = _q(order_tax_heads_total * HUNDRED / order_taxable_value)
        if implied_pct not in VALID_GST_RATE_SLABS:
            return [], _illegal_slab_exception(order, implied_pct)
        fallback_bucket: dict[str, Any] = {
            "taxable": order_taxable_value,
            "tax": order_tax_heads_total,
            "gross": order.total,
            "qty": order_qty,
            "hsn": order_hsn,
            "uqc": order_uqc,
            "rate_pct": implied_pct,
        }
        groups = {implied_pct / HUNDRED: fallback_bucket}

    rate_pcts: dict[Decimal, Decimal] = {}
    for rate in groups:
        pct = (rate * HUNDRED).quantize(PAISE, rounding=ROUND_HALF_UP)
        if pct not in VALID_GST_RATE_SLABS:
            return [], _illegal_slab_exception(order, pct)
        rate_pcts[rate] = pct

    ordered_rates = sorted(groups.keys())
    if len(ordered_rates) == 1:
        only_rate = ordered_rates[0]
        bucket = groups[only_rate]
        line_kwargs = {
            "taxable_value": order_taxable_value,
            "cgst": order_cgst,
            "sgst": order_sgst,
            "igst": order_igst,
        }
        pct = bucket.get("rate_pct", rate_pcts[only_rate])
        hsn = str(bucket["hsn"] or order_hsn)
        uqc = str(bucket["uqc"] or order_uqc).upper() or "PCS"
        qty = Decimal(bucket["qty"]) if Decimal(bucket["qty"]) > ZERO else order_qty
        return [
            GSPOutwardSupplyLine(
                doc_no=doc_no,
                invoice_number=doc_no,
                doc_date=order.order_date,
                supply_kind="b2b" if recipient_gstin else "b2c",
                recipient_gstin=recipient_gstin,
                place_of_supply=place_of_supply,
                hsn_code=hsn,
                uqc=uqc,
                quantity=qty,
                taxable_value=line_kwargs["taxable_value"],
                cgst=line_kwargs["cgst"],
                sgst=line_kwargs["sgst"],
                igst=line_kwargs["igst"],
                cess=ZERO,
                reverse_charge=False,
                inv_typ="R",
                orig_doc_no="",
                cdnur_typ="",
                gst_rate_pct=Decimal(pct),
            )
        ], None

    # Multiple resolved rates: allocate exact order taxable/tax totals across groups.
    sum_taxable = _q(sum((Decimal(groups[r]["taxable"]) for r in ordered_rates), ZERO))
    sum_tax = _q(sum((Decimal(groups[r]["tax"]) for r in ordered_rates), ZERO))
    principal_rate = max(
        ordered_rates,
        key=lambda r: (Decimal(groups[r]["gross"]), -r),
    )
    taxable_by_rate: dict[Decimal, Decimal] = {
        r: Decimal(groups[r]["taxable"]) for r in ordered_rates
    }
    residual_taxable = _q(order_taxable_value - sum_taxable)
    if residual_taxable != ZERO:
        taxable_by_rate[principal_rate] = max(
            ZERO, _q(taxable_by_rate[principal_rate] + residual_taxable)
        )

    def _allocate(total: Decimal, key: str) -> dict[Decimal, Decimal]:
        if total == ZERO:
            return {r: ZERO for r in ordered_rates}
        if sum_tax > ZERO:
            weights = {r: Decimal(groups[r]["tax"]) for r in ordered_rates}
        elif sum_taxable > ZERO:
            weights = {r: Decimal(groups[r]["taxable"]) for r in ordered_rates}
        else:
            weights = {r: ONE for r in ordered_rates}
        weight_total = sum(weights.values(), ZERO)
        if weight_total <= ZERO:
            weights = {r: ONE for r in ordered_rates}
            weight_total = Decimal(len(ordered_rates))
        alloc = {
            r: _q(total * weights[r] / weight_total) for r in ordered_rates
        }
        allocated = _q(sum(alloc.values(), ZERO))
        residual = _q(total - allocated)
        if residual != ZERO:
            alloc[principal_rate] = _q(alloc[principal_rate] + residual)
        return alloc

    if supply_is_intra:
        cgst_alloc = _allocate(order_cgst, "cgst")
        sgst_alloc = _allocate(order_sgst, "sgst")
        igst_alloc = {r: ZERO for r in ordered_rates}
    else:
        cgst_alloc = {r: ZERO for r in ordered_rates}
        sgst_alloc = {r: ZERO for r in ordered_rates}
        igst_alloc = _allocate(order_igst, "igst")

    output: list[GSPOutwardSupplyLine] = []
    for rate in ordered_rates:
        bucket = groups[rate]
        hsn = str(bucket["hsn"] or order_hsn)
        uqc = str(bucket["uqc"] or order_uqc).upper() or "PCS"
        qty = Decimal(bucket["qty"]) if Decimal(bucket["qty"]) > ZERO else order_qty
        output.append(
            GSPOutwardSupplyLine(
                doc_no=doc_no,
                invoice_number=doc_no,
                doc_date=order.order_date,
                supply_kind="b2b" if recipient_gstin else "b2c",
                recipient_gstin=recipient_gstin,
                place_of_supply=place_of_supply,
                hsn_code=hsn,
                uqc=uqc,
                quantity=qty,
                taxable_value=taxable_by_rate[rate],
                cgst=cgst_alloc[rate],
                sgst=sgst_alloc[rate],
                igst=igst_alloc[rate],
                cess=ZERO,
                reverse_charge=False,
                inv_typ="R",
                orig_doc_no="",
                cdnur_typ="",
                gst_rate_pct=rate_pcts[rate],
            )
        )
    return output, None


def _audit_shopify_order_tax(
    order: ShopifyOrder,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None,
) -> list[ReconciliationException]:
    """Audit Shopify collected tax against HSN effective-date rate slabs using exact Decimal."""
    if not order.lines:
        if order.taxes == ZERO and order.total > ZERO:
            return [
                ReconciliationException(
                    source="shopify",
                    code="ZERO_TAX_ON_TAXABLE_GOODS",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=order.total,
                    narration=(
                        f"Order {order.order_id} is priced at Rs {order.total} with Rs 0.00 GST "
                        "collected and no HSN annotation. Verify whether goods are 0% exempt or "
                        "GST was under-collected."
                    ),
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
    line_resolved: list[bool] = []
    line_hsns: list[str] = []

    for line in order.lines:
        entry, custom_rate, hsn_display = _resolve_line_hsn_rate_source(
            line, order, sku_overrides
        )
        resolved = entry is not None or custom_rate is not None
        line_resolved.append(resolved)
        line_hsns.append(hsn_display)

    expected_total_tax = ZERO
    resolved_rates: list[Decimal] = []
    all_resolved = True
    principal_rate: Decimal | None = None
    principal_basis = ZERO

    for line, gross, resolved, _hsn_display in zip(
        order.lines, line_grosses, line_resolved, line_hsns, strict=True
    ):
        if not resolved:
            all_resolved = False
            continue
        entry, custom_rate, _ = _resolve_line_hsn_rate_source(line, order, sku_overrides)
        if custom_rate is not None:
            rate = custom_rate
        elif entry is not None and entry.rate_rule in THRESHOLD_RATE_RULES:
            qty = line.quantity if line.quantity > ZERO else ONE
            if tax_inclusive:
                unit_paid = gross / qty
                max_low_inclusive = _q(entry.threshold_pretax * (ONE + entry.low_rate))
                rate = entry.low_rate if unit_paid <= max_low_inclusive else entry.high_rate
            else:
                unit_pretax = gross / qty
                rate = entry.low_rate if unit_pretax <= entry.threshold_pretax else entry.high_rate
        elif entry is not None:
            rate = entry.flat_rate
        else:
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

    if order.shipping > ZERO and principal_rate is not None:
        if tax_inclusive:
            ship_taxable = _q(order.shipping / (ONE + principal_rate))
            ship_tax = _q(order.shipping - ship_taxable)
        else:
            ship_tax = _q(order.shipping * principal_rate)
        expected_total_tax = _q(expected_total_tax + ship_tax)

    exceptions: list[ReconciliationException] = []
    hsn_codes = [code for code in line_hsns if code]

    if order.taxes == ZERO and order.total > ZERO:
        all_exempt = (
            len(order.lines) > 0
            and all_resolved
            and bool(resolved_rates)
            and all(rate == ZERO for rate in resolved_rates)
        )
        if not all_exempt:
            amount_diff = expected_total_tax if expected_total_tax > ZERO else order.total
            exceptions.append(
                ReconciliationException(
                    source="shopify",
                    code="ZERO_TAX_ON_TAXABLE_GOODS",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=amount_diff,
                    narration=(
                        f"Order {order.order_id} (Rs {order.total}) collected Rs 0.00 GST "
                        f"against expected slab tax of Rs {expected_total_tax}. Check whether "
                        "the HSN actually attracts 0% GST or charge/remit the shortfall."
                    ),
                    metadata={
                        "order_id": order.order_id,
                        "collected_tax": str(_q(order.taxes)),
                        "expected_tax": str(_q(expected_total_tax)),
                        "hsn_codes": hsn_codes,
                    },
                )
            )
    elif order.taxes > ZERO and len(order.lines) > 0 and all_resolved:
        tolerance = max(Decimal("0.10"), Decimal("0.02") * Decimal(len(order.lines)))
        diff = _q(order.taxes - expected_total_tax)
        if abs(diff) > tolerance:
            direction = "over_collected" if diff > ZERO else "under_collected"
            if diff > ZERO:
                narration = (
                    f"Order {order.order_id} collected GST Rs {order.taxes} vs expected slab "
                    f"tax Rs {expected_total_tax} (over-collected by Rs {diff}). Review CGST "
                    "Sec 76 over-collection risk and refund/reissue the tax invoice at the "
                    "correct HSN rate."
                )
            else:
                narration = (
                    f"Order {order.order_id} collected GST Rs {order.taxes} vs expected slab "
                    f"tax Rs {expected_total_tax} (under-collected by Rs {abs(diff)}). Review "
                    "HSN rate and remit the shortfall."
                )
            exceptions.append(
                ReconciliationException(
                    source="shopify",
                    code="TAX_RATE_MISMATCH",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=abs(diff),
                    narration=narration,
                    metadata={
                        "order_id": order.order_id,
                        "expected_tax": str(_q(expected_total_tax)),
                        "collected_tax": str(_q(order.taxes)),
                        "direction": direction,
                        "hsn_codes": hsn_codes,
                    },
                )
            )
    return exceptions


def _validate_refund_math(rf: RazorpaySettlement) -> bool:
    """Verify refund net debit matches gross + fee + tax (or gross when fee/tax are 0)."""
    abs_net = abs(_q(rf.net_credit))
    expected_with_fee = _q(rf.gross_amount + rf.gateway_fee + rf.gateway_tax)
    return abs_net == expected_with_fee and rf.gross_amount > ZERO


def reconcile_d2c_sales(
    orders: list[ShopifyOrder],
    shipments: list[ShiprocketShipment],
    settlements: list[RazorpaySettlement],
    seller_state: str,
    recon_date: date | None = None,
    credit_note_prefix: str = "CN",
    cn_number_allocator: Callable[[date, str], str] | None = None,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None = None,
) -> SalesReconSummary:
    """Reconcile Shopify orders against Shiprocket COD/RTO shipments and Razorpay settlements."""
    as_of_date = recon_date or date.today()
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

        if key in shipment_by_order:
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

        # Validate Indian Place-of-Supply state (quarantine GST to suspense if blank/invalid).
        buyer_code = _normalize_gst_state(order.buyer_state)
        buyer_state_missing = not buyer_code or buyer_code not in VALID_CANONICAL_STATES
        if buyer_state_missing:
            exceptions.append(
                ReconciliationException(
                    source="shopify",
                    code="MISSING_BUYER_STATE",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=order.taxes if order.taxes > ZERO else order.total,
                    narration=(
                        f"Order {order.order_id} is missing a valid Indian delivery state "
                        f"('{order.buyer_state}'). GST tax of Rs {order.taxes} is quarantined "
                        "in Sales_Tax_Suspense (not posted to Output CGST/SGST/IGST) until the "
                        "buyer's state is fixed."
                    ),
                    metadata={"order_id": order.order_id, "buyer_state": order.buyer_state},
                )
            )
            effective_buyer_state = ""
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

        # Audit collected Shopify GST against effective-date HSN rate slabs.
        exceptions.extend(_audit_shopify_order_tax(order, sku_overrides))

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
                            "Shiprocket record, so the exact Prepaid vs COD split is unknown."
                        ),
                        metadata={"order_id": order.order_id},
                    )
                )
                continue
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
                order_hsn = entry.code
                order_uqc = (entry.uqc or "PCS").strip().upper() or "PCS"
            elif first_line.hsn_code.strip():
                order_hsn = first_line.hsn_code.strip()
            total_order_qty = ZERO
            for ln in order.lines:
                total_order_qty = _q(
                    total_order_qty + (ln.quantity if ln.quantity > ZERO else ONE)
                )
            if total_order_qty > ZERO:
                order_qty = total_order_qty
            elif hsn_display:
                order_hsn = hsn_display

        legal_invoice_no = sanitize_gst_invoice_number(order.order_id)
        suspense_tax = ZERO
        rate_quarantined = False
        if buyer_state_missing:
            supply_type = TaxSupplyType.INTRA_STATE
            taxable_value = _q(order.total - order.taxes)
            suspense_tax = _q(order.taxes)
            cgst = ZERO
            sgst = ZERO
            igst = ZERO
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
                rate_quarantined = True
                exceptions.append(slab_exception)
                suspense_tax = _q(order.taxes)
                taxable_value = _q(order.total - order.taxes)
                cgst = ZERO
                sgst = ZERO
                igst = ZERO
            else:
                outward_supply_lines.extend(breakdown_lines)
        tax_suspended = buyer_state_missing or rate_quarantined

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
                raw_cn_date = ship.rto_delivered_date or as_of_date
                cn_date = max(raw_cn_date, order.order_date)
                cn_no = _allocate_cn_no(cn_date)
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
                if tax_suspended:
                    cn_cgst = ZERO
                    cn_sgst = ZERO
                    cn_igst = ZERO
                    cn_suspense_tax = raw_cn_tax
                    cn_taxable = _q(partial_return_total - raw_cn_tax)
                    cn_supply_type = supply_type
                    cn_buyer_state = "" if buyer_state_missing else effective_buyer_state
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

                cn_date = max(latest_valid_refund_date or as_of_date, order.order_date)
                cn_no = _allocate_cn_no(cn_date)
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
                    quantity=_q(order_qty * partial_return_total / order.total),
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
                            f"Prepaid order {order.order_id} returned to warehouse (RTO Credit "
                            f"Note issued), but Rs {refund_gap} customer refund has not settled "
                            "on Razorpay yet."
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
