"""Deterministic sales product catalogue derived from uploaded Shopify orders.

Uses the reconciliation engine's own product-key, HSN and GST-rate resolution so
the product list agrees exactly with the saved monthly sales returns. Exact
Decimal money only: zero AI/HTTP imports and zero floats.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from src.engine.gst import (
    FIVE_CRORE_INR,
    HUNDRED as _HUNDRED,
    lookup_hsn,
)
from src.engine.reconcile_sales import (
    ZERO,
    _entry_rate,
    _is_tax_inclusive,
    _lookup_sku_override,
    _order_line_grosses,
    _q,
    order_line_value_with_tax,
    product_key,
    with_charged_rates,
)
from src.engine.shopify_sync import _propose_hsn_from_product
from src.schema import SalesProduct, ShopifyOrder, SKUHsnOverrideRecord

PAISE = Decimal("0.01")
_SOURCE_RANK = {"missing": 0, "lemon_guess": 1, "shopify": 2, "founder": 3}


def _override_active(override: SKUHsnOverrideRecord, on_date: date) -> bool:
    if override.effective_from is not None and on_date < override.effective_from:
        return False
    if override.effective_to is not None and on_date > override.effective_to:
        return False
    return True


def _resolve_product_line(
    order: ShopifyOrder,
    line_index: int,
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None,
    *,
    supply_date: date | None,
) -> tuple[str, str, Decimal | None]:
    """Return (hsn_code, hsn_source, gst_rate_pct) for one order line."""
    line = order.lines[line_index]
    key = product_key(line.sku, line.title)
    on_date = supply_date or order.order_date
    override = _lookup_sku_override(sku_overrides, key)
    override_hsn = ""
    override_rate: Decimal | None = None
    if override is not None and _override_active(override, on_date):
        override_hsn = override.hsn_code.strip()
        override_rate = override.custom_gst_rate
    line_hsn = line.hsn_code.strip()
    if override_hsn:
        hsn_code = override_hsn
        hsn_source = "founder"
    elif line_hsn:
        hsn_code = line_hsn
        hsn_source = "shopify"
    else:
        guessed = _propose_hsn_from_product(line.title, "")
        if guessed:
            hsn_code = guessed
            hsn_source = "lemon_guess"
        else:
            hsn_code = ""
            hsn_source = "missing"

    rate: Decimal | None = None
    sold_without_gst = order.taxes <= ZERO or line.tax_rate_pct == ZERO or line.taxable is False
    if order.zero_gst_confirmed and sold_without_gst:
        rate = ZERO
    elif override_rate is not None:
        rate = override_rate
    else:
        # Use the engine's HSN resolver for override / Shopify / guessed codes.
        entry = None
        if hsn_code:
            entry = lookup_hsn(hsn_code, supply_date=on_date)
        if entry is not None and not (order.gst_in_price and line.tax_rate_pct is not None):
            tax_inclusive = _is_tax_inclusive(order)
            grosses, _ = _order_line_grosses(order, tax_inclusive=tax_inclusive)
            rate = _entry_rate(entry, line, grosses[line_index], tax_inclusive=tax_inclusive)
        elif line.tax_rate_pct is not None and not (
            # Nothing charged says nothing about the rate of the product.
            line.tax_rate_pct == ZERO and order.taxes > ZERO
        ):
            rate = (line.tax_rate_pct / _HUNDRED).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
    gst_rate_pct = (
        (rate * _HUNDRED).quantize(PAISE, rounding=ROUND_HALF_UP)
        if rate is not None
        else None
    )
    return hsn_code, hsn_source, gst_rate_pct


def list_sales_products(
    orders: Iterable[ShopifyOrder],
    sku_overrides: dict[str, SKUHsnOverrideRecord] | None,
    *,
    aato_inr: Decimal,
    supply_date: date | None = None,
) -> list[SalesProduct]:
    """Summarise sales by product key, biggest sales first."""
    aato = Decimal(str(aato_inr)) if not isinstance(aato_inr, Decimal) else aato_inr
    min_digits = 6 if aato > FIVE_CRORE_INR else 4
    buckets: dict[str, dict[str, Any]] = {}

    for raw_order in orders:
        order = with_charged_rates(raw_order, sku_overrides)
        order_key = " ".join(order.order_id.strip().lstrip("#").split()).upper() or order.order_id
        for idx, line in enumerate(order.lines):
            key = product_key(line.sku, line.title)
            if not key:
                continue
            hsn_code, hsn_source, gst_rate_pct = _resolve_product_line(
                order,
                idx,
                sku_overrides,
                supply_date=supply_date,
            )
            value = order_line_value_with_tax(order, idx, sku_overrides)
            bucket = buckets.get(key)
            if bucket is None:
                bucket = {
                    "product_key": key,
                    "sku": line.sku.strip(),
                    "title": line.title.strip(),
                    "order_keys": set(),
                    "sales_value": ZERO,
                    "hsn_code": hsn_code,
                    "hsn_source": hsn_source,
                    "gst_rate_pct": gst_rate_pct,
                }
                buckets[key] = bucket
            else:
                if not bucket["sku"] and line.sku.strip():
                    bucket["sku"] = line.sku.strip()
                if not bucket["title"] and line.title.strip():
                    bucket["title"] = line.title.strip()
                current_source = str(bucket["hsn_source"])
                ranked = (_SOURCE_RANK.get(hsn_source, 0), hsn_code or "")
                current_ranked = (
                    _SOURCE_RANK.get(current_source, 0),
                    str(bucket["hsn_code"] or ""),
                )
                if ranked > current_ranked:
                    bucket["hsn_code"] = hsn_code
                    bucket["hsn_source"] = hsn_source
                if bucket["gst_rate_pct"] is None and gst_rate_pct is not None:
                    bucket["gst_rate_pct"] = gst_rate_pct
            order_keys = bucket["order_keys"]
            if isinstance(order_keys, set):
                order_keys.add(order_key)
            bucket["sales_value"] = _q(Decimal(bucket["sales_value"]) + value)

    products: list[SalesProduct] = []
    for bucket in buckets.values():
        code = str(bucket["hsn_code"] or "").strip()
        source = str(bucket["hsn_source"] or "missing")
        if not code:
            source = "missing"
        valid_digits = bool(code) and code.isascii() and code.isdigit()
        needs_code = (not valid_digits) or len(code) < min_digits
        order_keys = bucket["order_keys"]
        products.append(
            SalesProduct(
                product_key=str(bucket["product_key"]),
                sku=str(bucket["sku"]),
                title=str(bucket["title"]),
                orders_count=len(order_keys) if isinstance(order_keys, set) else 0,
                sales_value=_q(Decimal(bucket["sales_value"])),
                hsn_code=code,
                hsn_source=source,
                gst_rate_pct=bucket["gst_rate_pct"],
                needs_code=needs_code,
                min_digits=min_digits,
            )
        )
    products.sort(key=lambda item: (-item.sales_value, item.product_key))
    return products
