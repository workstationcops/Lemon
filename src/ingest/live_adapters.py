"""Pure deterministic exact-Decimal adapters converting live API JSON payloads to Lemon schemas.

Zero AI/HTTP imports, zero float() calls, and zero float literals.
Converts:
- Shopify Admin GraphQL 2026-07+ Order nodes -> list[ShopifyOrder]
- Shiprocket External API /v1/external/orders JSON -> list[ShiprocketShipment]
(Razorpay live JSON already uses src.ingest.razorpay_csv.parse_razorpay_recon_api_payload.)
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import json
import re
from typing import Any

from src.ingest.shiprocket_csv import (
    _parse_payment_mode,
    _parse_shipment_status,
    is_customer_return,
)
from src.ingest.shopify_csv import (
    COD_WORD_PATTERN,
    GSTIN_PATTERN,
    INVALID_ORDER_DATE_SENTINEL,
    PARTIAL_COD_PATTERN,
    normalize_country,
    normalize_state_code,
    parse_ist_date,
    parse_optional_ist_date,
)
from src.schema import (
    MAX_SAFE_MONEY,
    PaymentMode,
    ShiprocketShipment,
    ShopifyOrder,
    ShopifyOrderLine,
    ShopifyTaxLine,
)

ZERO = Decimal("0.00")
ONE = Decimal("1")
HUNDRED = Decimal("100")


def _dec(raw: Any, default: Decimal = ZERO) -> Decimal:
    if raw is None or isinstance(raw, bool):
        return default
    text = str(raw).strip().replace(",", "")
    if not text:
        return default
    try:
        val = Decimal(text)
    except InvalidOperation:
        return default
    if not val.is_finite() or abs(val) > MAX_SAFE_MONEY:
        return default
    return val


def _money_set_amount(container: Any) -> Decimal:
    if not isinstance(container, Mapping):
        return ZERO
    shop_money = container.get("shopMoney")
    if isinstance(shop_money, Mapping):
        return _dec(shop_money.get("amount"), ZERO)
    return _dec(container.get("amount"), ZERO)


def _extract_shopify_gstin(note: str, custom_attrs: Any) -> str:
    blobs: list[str] = [note or ""]
    if isinstance(custom_attrs, list):
        for item in custom_attrs:
            if isinstance(item, Mapping):
                blobs.append(str(item.get("key") or ""))
                blobs.append(str(item.get("value") or ""))
    joined = " ".join(blobs).upper()
    match = GSTIN_PATTERN.search(joined)
    return match.group(0) if match else ""


def _parse_shopify_payment_mode(
    gateways: list[str], financial_status: str
) -> tuple[PaymentMode, str]:
    joined = ", ".join(g for g in gateways if g).strip()
    lower = joined.lower()
    fin = (financial_status or "").strip().lower()
    if PARTIAL_COD_PATTERN.search(lower):
        return PaymentMode.PARTIAL_COD, joined
    if COD_WORD_PATTERN.search(lower) or "cash on delivery" in lower:
        if "partially_paid" in fin or "partial" in fin:
            return PaymentMode.PARTIAL_COD, joined
        return PaymentMode.COD, joined
    if "partially_paid" in fin and ("cod" in lower or "cash" in lower):
        return PaymentMode.PARTIAL_COD, joined
    return PaymentMode.PREPAID, joined


def _parse_tax_line_rate(raw_line: Mapping[str, Any]) -> Decimal | None:
    rate_pct = raw_line.get("ratePercentage")
    if rate_pct is not None and str(rate_pct).strip() != "":
        val = _dec(rate_pct, Decimal("-1"))
        if val >= ZERO:
            return val
    rate = raw_line.get("rate")
    if rate is not None and str(rate).strip() != "":
        val = _dec(rate, Decimal("-1"))
        if val >= ZERO:
            return (val * HUNDRED) if val <= ONE else val
    title = str(raw_line.get("title") or "")
    m = re.search(r"(\d+(?:\.\d+)?)\s*%", title)
    if m:
        return _dec(m.group(1), ZERO)
    return None


def _extract_transaction_refs(transactions: Any) -> tuple[str, ...]:
    refs: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        cleaned = raw.strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            refs.append(cleaned)

    if not isinstance(transactions, list):
        return ()
    for tx in transactions:
        if not isinstance(tx, Mapping):
            continue
        tx_id = str(tx.get("id") or "").strip()
        if tx_id:
            add(tx_id.rsplit("/", 1)[-1])
        # A JSON field: it can come as an object or as text that holds one.
        parsed = tx.get("receiptJson")
        if isinstance(parsed, str) and parsed.strip().startswith("{"):
            try:
                parsed = json.loads(parsed)
            except json.JSONDecodeError:
                parsed = None
        if isinstance(parsed, Mapping):
            for key in ("payment_id", "razorpay_payment_id", "order_id", "id", "x_gateway_reference"):
                val = parsed.get(key)
                if val is not None and str(val).strip():
                    add(str(val))
    return tuple(refs)


def parse_shopify_graphql_orders(
    nodes: Iterable[Mapping[str, Any]],
) -> list[ShopifyOrder]:
    """Convert Shopify Admin GraphQL 2026-07+ order nodes into exact Decimal ShopifyOrder objects."""
    orders: list[ShopifyOrder] = []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        order_name = str(node.get("name") or "").strip()
        gid = str(node.get("id") or "").strip()
        numeric_id = gid.rsplit("/", 1)[-1] if "/" in gid else gid
        order_id = order_name or numeric_id
        if not order_id:
            continue

        created_raw = str(node.get("createdAt") or "").strip()
        order_date = INVALID_ORDER_DATE_SENTINEL
        order_date_valid = False
        date_err = ""
        if created_raw:
            try:
                order_date = parse_ist_date(created_raw)
                order_date_valid = True
            except ValueError as exc:
                date_err = str(exc)

        cancelled_raw = str(node.get("cancelledAt") or "").strip()
        cancelled_at: date | None = None
        if cancelled_raw:
            try:
                cancelled_at = parse_optional_ist_date(cancelled_raw)
            except ValueError:
                cancelled_at = None

        fin_status = str(node.get("displayFinancialStatus") or "").strip().lower()
        ful_status = str(node.get("displayFulfillmentStatus") or "").strip().lower()
        currency = str(node.get("currencyCode") or "INR").strip().upper() or "INR"
        note = str(node.get("note") or "").strip()
        custom_attrs = node.get("customAttributes")

        raw_gateways = node.get("paymentGatewayNames")
        gateways = [str(g).strip() for g in raw_gateways if str(g).strip()] if isinstance(raw_gateways, list) else []
        payment_mode, payment_gateway = _parse_shopify_payment_mode(gateways, fin_status)

        raw_ship_addr = node.get("shippingAddress")
        ship_addr: Mapping[str, Any] = raw_ship_addr if isinstance(raw_ship_addr, Mapping) else {}
        raw_bill_addr = node.get("billingAddress")
        bill_addr: Mapping[str, Any] = raw_bill_addr if isinstance(raw_bill_addr, Mapping) else {}
        buyer_name = str(ship_addr.get("name") or bill_addr.get("name") or "").strip()
        raw_state = str(
            ship_addr.get("provinceCode")
            or ship_addr.get("province")
            or bill_addr.get("provinceCode")
            or bill_addr.get("province")
            or ""
        ).strip()
        raw_country = str(
            ship_addr.get("countryCodeV2") or bill_addr.get("countryCodeV2") or "IN"
        ).strip()
        buyer_state = normalize_state_code(raw_state) if raw_state else ""
        shipping_country = normalize_country(raw_country)
        buyer_gstin = _extract_shopify_gstin(note, custom_attrs)

        subtotal = _money_set_amount(node.get("subtotalPriceSet"))
        shipping = _money_set_amount(node.get("totalShippingPriceSet"))
        discount = _money_set_amount(node.get("totalDiscountsSet"))
        taxes = _money_set_amount(node.get("totalTaxSet"))
        total = _money_set_amount(node.get("totalPriceSet"))
        refunded = _money_set_amount(node.get("totalRefundedSet"))

        order_tax_lines: list[ShopifyTaxLine] = []
        raw_order_taxes = node.get("taxLines")
        if isinstance(raw_order_taxes, list):
            for tl in raw_order_taxes:
                if not isinstance(tl, Mapping):
                    continue
                order_tax_lines.append(
                    ShopifyTaxLine(
                        name=str(tl.get("title") or "").strip(),
                        rate_pct=_parse_tax_line_rate(tl),
                        amount=_money_set_amount(tl.get("priceSet")),
                    )
                )

        items_container = node.get("lineItems")
        raw_items: list[Any]
        if isinstance(items_container, Mapping):
            maybe_nodes = items_container.get("nodes")
            raw_items = maybe_nodes if isinstance(maybe_nodes, list) else []
        elif isinstance(items_container, list):
            raw_items = items_container
        else:
            raw_items = []
        lines: list[ShopifyOrderLine] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            title = str(item.get("title") or "").strip() or "Shopify Item"
            sku = str(item.get("sku") or "").strip()
            qty = _dec(item.get("quantity"), ONE)
            if qty <= ZERO:
                qty = ONE
            unit_price = _money_set_amount(item.get("originalUnitPriceSet"))
            line_disc = _money_set_amount(item.get("totalDiscountSet"))
            taxable_raw = item.get("taxable")
            taxable = bool(taxable_raw) if isinstance(taxable_raw, bool) else None

            hsn_code = ""
            variant = item.get("variant")
            if isinstance(variant, Mapping):
                inv = variant.get("inventoryItem")
                if isinstance(inv, Mapping):
                    hsn_code = str(inv.get("harmonizedSystemCode") or "").strip()

            line_rate_pct: Decimal | None = None
            raw_line_taxes = item.get("taxLines")
            if isinstance(raw_line_taxes, list) and raw_line_taxes:
                rates = [
                    r
                    for r in (
                        _parse_tax_line_rate(tl)
                        for tl in raw_line_taxes
                        if isinstance(tl, Mapping)
                    )
                    if r is not None
                ]
                if rates:
                    # Combine CGST + SGST lines (e.g. 2.5% + 2.5% -> 5%)
                    line_rate_pct = sum(rates, ZERO)

            lines.append(
                ShopifyOrderLine(
                    sku=sku,
                    title=title,
                    quantity=qty,
                    unit_price=unit_price,
                    line_discount=line_disc,
                    hsn_code=hsn_code,
                    tax_rate_pct=line_rate_pct,
                    taxable=taxable,
                )
            )

        payment_refs = _extract_transaction_refs(node.get("transactions"))

        orders.append(
            ShopifyOrder(
                order_id=order_id,
                order_date=order_date,
                order_date_valid=order_date_valid,
                raw_order_date=created_raw,
                date_parse_error=date_err,
                financial_status=fin_status,
                fulfillment_status=ful_status,
                cancelled_at=cancelled_at,
                payment_mode=payment_mode,
                payment_gateway=payment_gateway,
                buyer_name=buyer_name,
                buyer_state=buyer_state,
                buyer_gstin=buyer_gstin,
                shopify_id=numeric_id,
                shipping_country=shipping_country,
                payment_references=payment_refs,
                tax_lines=tuple(order_tax_lines),
                subtotal=subtotal,
                shipping=shipping,
                discount_amount=discount,
                taxes=taxes,
                total=total,
                refunded_amount=refunded,
                currency=currency,
                lines=tuple(lines),
                notes=note,
            )
        )
    return orders


_SHIPROCKET_DATETIME_FORMATS: tuple[str, ...] = (
    "%d %b %Y, %I:%M %p",
    "%d %B %Y, %I:%M %p",
    "%d %b %Y %I:%M %p",
    "%d %B %Y %I:%M %p",
    "%d %b %Y, %H:%M:%S",
    "%d %b %Y, %H:%M",
    "%d %b %Y",
    "%d %B %Y",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%d-%m-%Y %H:%M:%S",
    "%d-%m-%Y %I:%M %p",
)
_HOVER_PAID_DATE_RE = re.compile(
    r"(?:received|remitted|paid)[^0-9]*([0-9]{1,2}\s+[A-Za-z]{3,9}\s+[0-9]{4}|[0-9]{4}-[0-9]{2}-[0-9]{2}|[0-9]{2}-[0-9]{2}-[0-9]{4})",
    re.IGNORECASE,
)


def _parse_shiprocket_date(text: str) -> date | None:
    cleaned = " ".join(text.strip().split())
    if not cleaned:
        return None
    low = cleaned.lower()
    if low in {"null", "none", "n/a", "-", "--"} or low.startswith("0000-00-00"):
        return None
    for fmt in _SHIPROCKET_DATETIME_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return parse_optional_ist_date(cleaned)


def _opt_date(raw: Any, field_name: str, errors: list[str]) -> date | None:
    text = str(raw or "").strip()
    if not text:
        return None
    low = text.lower()
    if low in {"null", "none", "n/a", "-", "--"} or low.startswith("0000-00-00"):
        return None
    try:
        return _parse_shiprocket_date(text)
    except ValueError:
        errors.append(f"{field_name}={text!r}")
        return None


def parse_shiprocket_api_orders(
    payload: Mapping[str, Any] | Iterable[Mapping[str, Any]],
) -> list[ShiprocketShipment]:
    """Convert Shiprocket /v1/external/orders JSON payload into exact Decimal ShiprocketShipments."""
    if isinstance(payload, Mapping):
        raw_rows = payload.get("data")
        rows: Iterable[Mapping[str, Any]] = raw_rows if isinstance(raw_rows, list) else []
    else:
        rows = payload

    shipments: list[ShiprocketShipment] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        order_id = str(
            row.get("channel_order_id") or row.get("order_id") or row.get("id") or ""
        ).strip()

        # Shiprocket embeds shipment info in "shipments" list or dict
        raw_ships = row.get("shipments")
        ship_obj: Mapping[str, Any] = {}
        if isinstance(raw_ships, list) and raw_ships and isinstance(raw_ships[0], Mapping):
            ship_obj = raw_ships[0]
        elif isinstance(raw_ships, Mapping):
            ship_obj = raw_ships

        awb = str(
            ship_obj.get("awb")
            or ship_obj.get("awb_code")
            or row.get("awb_code")
            or row.get("awb")
            or ""
        ).strip()
        if not order_id and not awb:
            continue

        status_raw = str(
            row.get("status")
            or ship_obj.get("status")
            or row.get("status_code")
            or "DISPATCHED"
        ).strip()
        courier = str(
            ship_obj.get("courier")
            or ship_obj.get("courier_name")
            or row.get("courier_name")
            or ""
        ).strip()

        order_amount = _dec(row.get("total") or row.get("order_amount"), ZERO)
        payment_raw = str(row.get("payment_method") or row.get("payment_mode") or "").strip()
        cod_amount = _dec(
            row.get("cod_amount") or ship_obj.get("cod_amount") or row.get("cod_charges"),
            ZERO,
        )
        payment_mode = _parse_payment_mode(payment_raw, cod_amount)
        if payment_mode == PaymentMode.COD and cod_amount == ZERO and order_amount > ZERO:
            cod_amount = order_amount

        remitted_amount = _dec(
            row.get("cod_remitted_amount")
            or row.get("remitted_amount")
            or ship_obj.get("remitted_amount"),
            ZERO,
        )
        remittance_utr = str(
            row.get("remittance_utr")
            or row.get("utr")
            or ship_obj.get("utr")
            or ""
        ).strip()
        remittance_status = str(
            row.get("remittance_status") or ship_obj.get("remittance_status") or ""
        ).strip().lower()
        hover_text = str(
            row.get("cod_recieved_hover_text")
            or row.get("cod_received_hover_text")
            or ""
        ).strip()

        date_errors: list[str] = []
        remittance_date = _opt_date(
            row.get("remittance_date") or ship_obj.get("remittance_date"),
            "remittance_date",
            date_errors,
        )
        if (
            payment_mode == PaymentMode.COD
            and remitted_amount == ZERO
            and cod_amount > ZERO
            and (
                "payment received" in hover_text.lower()
                or remittance_status in {"remitted", "paid", "settled", "completed"}
                or bool(remittance_utr)
            )
        ):
            remitted_amount = cod_amount
            if remittance_date is None and hover_text:
                m_dt = _HOVER_PAID_DATE_RE.search(hover_text)
                if m_dt:
                    try:
                        remittance_date = _parse_shiprocket_date(m_dt.group(1))
                    except ValueError:
                        pass
        dispatch_date = _opt_date(
            ship_obj.get("shipped_date") or row.get("shipped_date") or row.get("created_at"),
            "shipped_date",
            date_errors,
        )
        rto_date = _opt_date(
            ship_obj.get("rto_delivered_date") or row.get("rto_delivered_date"),
            "rto_delivered_date",
            date_errors,
        )

        forward_freight = _dec(
            ship_obj.get("freight_charges")
            or row.get("freight_charges")
            or row.get("applied_weight_amount"),
            ZERO,
        )
        rto_freight = _dec(
            ship_obj.get("rto_charges") or row.get("rto_charges") or row.get("rto_freight"),
            ZERO,
        )
        weight_disc = _dec(
            row.get("weight_discrepancy_charge")
            or row.get("excess_weight_charge")
            or ship_obj.get("weight_discrepancy"),
            ZERO,
        )

        shipments.append(
            ShiprocketShipment(
                order_id=order_id,
                awb=awb,
                courier_name=courier,
                status=_parse_shipment_status(status_raw),
                is_customer_return=is_customer_return(status_raw),
                payment_mode=payment_mode,
                order_amount=order_amount,
                cod_amount=cod_amount,
                cod_remitted_amount=remitted_amount,
                remittance_utr=remittance_utr,
                remittance_date=remittance_date,
                forward_freight=forward_freight,
                rto_freight=rto_freight,
                weight_discrepancy_charge=weight_disc,
                dispatch_date=dispatch_date,
                rto_delivered_date=rto_date,
                date_parse_errors=tuple(date_errors),
            )
        )
    return shipments
