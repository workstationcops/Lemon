"""Deterministic Shopify order CSV normalizer using exact Decimal fields."""

from __future__ import annotations

import csv
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import StringIO

from src.schema import PaymentMode, ShopifyOrder, ShopifyOrderLine

ZERO = Decimal("0.00")

# Valid Indian GST state codes: 01-38, 97 (Other Territory), 99 (Centre Jurisdiction)
GSTIN_PATTERN = re.compile(
    r"\b(?:0[1-9]|[12][0-9]|3[0-8]|97|99)[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b"
)
COD_WORD_PATTERN = re.compile(r"\bcod\b", re.IGNORECASE)
PARTIAL_COD_PATTERN = re.compile(r"\bpartial[\s_-]+cod\b", re.IGNORECASE)
CURRENCY_PREFIX_PATTERN = re.compile(r"(?:₹|\binr\b|\brs\.?)", re.IGNORECASE)

# Canonical 2-letter Indian GST/state codes (also maps legacy/ISO variants OR->OD, UT->UK, TG->TS, CT->CG)
INDIAN_STATE_CODES: dict[str, str] = {
    "AN": "AN",
    "ANDAMAN AND NICOBAR ISLANDS": "AN",
    "ANDAMAN AND NICOBAR": "AN",
    "AP": "AP",
    "ANDHRA PRADESH": "AP",
    "AR": "AR",
    "ARUNACHAL PRADESH": "AR",
    "AS": "AS",
    "ASSAM": "AS",
    "BR": "BR",
    "BIHAR": "BR",
    "CH": "CH",
    "CHANDIGARH": "CH",
    "CG": "CG",
    "CT": "CG",
    "CHHATTISGARH": "CG",
    "DD": "DN",
    "DN": "DN",
    "DNHDD": "DN",
    "DADRA AND NAGAR HAVELI": "DN",
    "DAMAN AND DIU": "DN",
    "DADRA AND NAGAR HAVELI AND DAMAN AND DIU": "DN",
    "DL": "DL",
    "DELHI": "DL",
    "NEW DELHI": "DL",
    "NCT OF DELHI": "DL",
    "GA": "GA",
    "GOA": "GA",
    "GJ": "GJ",
    "GUJARAT": "GJ",
    "HR": "HR",
    "HARYANA": "HR",
    "HP": "HP",
    "HIMACHAL PRADESH": "HP",
    "JK": "JK",
    "JAMMU AND KASHMIR": "JK",
    "JH": "JH",
    "JHARKHAND": "JH",
    "KA": "KA",
    "KARNATAKA": "KA",
    "KL": "KL",
    "KERALA": "KL",
    "LA": "LA",
    "LADAKH": "LA",
    "LD": "LD",
    "LAKSHADWEEP": "LD",
    "MP": "MP",
    "MADHYA PRADESH": "MP",
    "MH": "MH",
    "MAHARASHTRA": "MH",
    "MN": "MN",
    "MANIPUR": "MN",
    "ML": "ML",
    "MEGHALAYA": "ML",
    "MZ": "MZ",
    "MIZORAM": "MZ",
    "NL": "NL",
    "NAGALAND": "NL",
    "OD": "OD",
    "OR": "OD",
    "ODISHA": "OD",
    "ORISSA": "OD",
    "PY": "PY",
    "PUDUCHERRY": "PY",
    "PONDICHERRY": "PY",
    "PB": "PB",
    "PUNJAB": "PB",
    "RJ": "RJ",
    "RAJASTHAN": "RJ",
    "SK": "SK",
    "SIKKIM": "SK",
    "TN": "TN",
    "TAMIL NADU": "TN",
    "TS": "TS",
    "TG": "TS",
    "TELANGANA": "TS",
    "TR": "TR",
    "TRIPURA": "TR",
    "UP": "UP",
    "UTTAR PRADESH": "UP",
    "UK": "UK",
    "UT": "UK",
    "UTTARAKHAND": "UK",
    "UTTARANCHAL": "UK",
    "WB": "WB",
    "WEST BENGAL": "WB",
    "OT": "OT",
    "OTHER TERRITORY": "OT",
    "CI": "CI",
    "CENTRE JURISDICTION": "CI",
}


def normalize_order_id(raw_id: str) -> str:
    """Normalize order identifiers (#1001, 1001, ' #1001 ') to canonical uppercase key."""
    return raw_id.strip().lstrip("#").strip().upper()


def normalize_state_code(raw_state: str) -> str:
    """Normalize Indian state name or 2-letter ISO/GST code into canonical 2-letter code."""
    cleaned = " ".join(raw_state.strip().upper().replace("&", "AND").split())
    if not cleaned:
        return ""
    return INDIAN_STATE_CODES.get(cleaned, cleaned)


def extract_gstin_from_text(*texts: str) -> str:
    """Extract the first valid-format 15-character Indian GSTIN from Shopify notes/attributes."""
    for text in texts:
        if not text:
            continue
        match = GSTIN_PATTERN.search(text.upper())
        if match:
            return match.group(0)
    return ""


def parse_decimal(raw: str | None, default: Decimal = ZERO) -> Decimal:
    """Parse Rupee string (including commas or currency prefixes) into finite exact Decimal."""
    if raw is None:
        return default
    cleaned = CURRENCY_PREFIX_PATTERN.sub("", raw.strip()).replace(",", "").strip()
    if not cleaned:
        return default
    try:
        value = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid Decimal monetary value: {raw!r}") from exc
    if not value.is_finite():
        raise ValueError(f"Non-finite Decimal monetary value is forbidden: {raw!r}")
    return value


def parse_date_safe(raw: str | None, fallback: date) -> date:
    """Parse ISO, Shopify timestamp, DD-MM-YYYY, or DD-Mon-YYYY date string cleanly."""
    if not raw or not raw.strip():
        return fallback
    token = raw.strip()
    if len(token) >= 10 and token[4] == "-" and token[7] == "-":
        try:
            return date.fromisoformat(token[:10])
        except ValueError:
            pass
    date_part = token.split()[0]
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d/%b/%Y", "%d-%B-%Y"):
        try:
            return datetime.strptime(date_part, fmt).date()
        except ValueError:
            continue
    return fallback


def _detect_payment_mode(
    payment_method: str,
    financial_status: str,
    tags: str,
) -> PaymentMode:
    """Classify Prepaid vs COD vs Partial COD using strict word boundaries (avoids 'coupon_code')."""
    haystack = f"{payment_method} {tags}".lower().replace("_", " ").replace("-", " ")
    if PARTIAL_COD_PATTERN.search(haystack) or financial_status == "partially_paid":
        return PaymentMode.PARTIAL_COD
    if COD_WORD_PATTERN.search(haystack) or "cash on delivery" in haystack:
        return PaymentMode.COD
    if financial_status == "pending" and not payment_method.strip():
        return PaymentMode.COD
    return PaymentMode.PREPAID


def parse_shopify_orders_csv(csv_text: str) -> list[dict[str, Decimal | str]]:
    """Parse exported Shopify orders CSV rows into exact Decimal amounts (Stage 00 API)."""
    reader = csv.DictReader(StringIO(csv_text))
    rows: list[dict[str, Decimal | str]] = []
    for raw in reader:
        order_id = (raw.get("Name") or raw.get("Id") or "").strip()
        if not order_id:
            continue
        rows.append(
            {
                "order_id": order_id,
                "financial_status": (raw.get("Financial Status") or "").strip().lower(),
                "fulfillment_status": (raw.get("Fulfillment Status") or "").strip().lower(),
                "shipping_province": (raw.get("Shipping Province") or "").strip(),
                "subtotal": parse_decimal(raw.get("Subtotal")),
                "discount_amount": parse_decimal(raw.get("Discount Amount")),
                "taxes": parse_decimal(raw.get("Taxes")),
                "total": parse_decimal(raw.get("Total")),
            }
        )
    return rows


def parse_shopify_orders(
    csv_text: str,
    default_date: date | None = None,
) -> list[ShopifyOrder]:
    """Parse full Shopify Orders export CSV, grouping continuation line-item rows safely.

    Only rows with blank Financial Status AND blank Total are merged as continuation
    SKUs of the preceding order. Duplicate full order rows (with populated Total or
    Financial Status) are preserved as separate ShopifyOrder records so the reconciler
    can explicitly flag DUPLICATE_SHOPIFY_ORDER instead of silently dropping them.
    """
    if not csv_text or not csv_text.strip():
        return []

    fallback_date = default_date or date.today()
    reader = csv.DictReader(StringIO(csv_text.lstrip("\ufeff")))

    entries: list[dict[str, object]] = []
    last_entry_by_key: dict[str, dict[str, object]] = {}

    for raw in reader:
        raw_name = (raw.get("Name") or raw.get("Order ID") or raw.get("Id") or "").strip()
        if not raw_name:
            continue
        key = normalize_order_id(raw_name)

        line_name = (raw.get("Lineitem name") or raw.get("Product") or "").strip()
        line_sku = (raw.get("Lineitem sku") or raw.get("SKU") or "").strip()
        line_qty = parse_decimal(raw.get("Lineitem quantity"), Decimal("1"))
        line_price = parse_decimal(raw.get("Lineitem price"), ZERO)
        line_discount = parse_decimal(raw.get("Lineitem discount"), ZERO)
        line_hsn = (raw.get("HSN") or raw.get("Lineitem hsn") or "").strip()

        line_obj = (
            ShopifyOrderLine(
                sku=line_sku,
                title=line_name,
                quantity=line_qty,
                unit_price=line_price,
                line_discount=line_discount,
                hsn_code=line_hsn,
            )
            if (line_name or line_sku)
            else None
        )

        raw_financial = (raw.get("Financial Status") or "").strip()
        raw_total = (raw.get("Total") or "").strip()
        is_continuation_row = key in last_entry_by_key and not raw_financial and not raw_total

        if is_continuation_row:
            if line_obj is not None:
                lines_list = last_entry_by_key[key]["lines"]
                assert isinstance(lines_list, list)
                lines_list.append(line_obj)
            continue

        financial_status = raw_financial.lower()
        fulfillment_status = (raw.get("Fulfillment Status") or "").strip().lower()
        cancelled_at_raw = (raw.get("Cancelled at") or "").strip()
        if cancelled_at_raw and not fulfillment_status:
            fulfillment_status = "cancelled"

        payment_gateway = (
            raw.get("Payment Method")
            or raw.get("Payment Gateway")
            or raw.get("Payment References")
            or ""
        ).strip()
        tags = (raw.get("Tags") or "").strip()
        notes = (raw.get("Notes") or "").strip()
        note_attrs = (raw.get("Note Attributes") or "").strip()
        explicit_gstin = (raw.get("Buyer GSTIN") or raw.get("GSTIN") or "").strip()

        buyer_gstin = extract_gstin_from_text(explicit_gstin, note_attrs, notes, tags)
        buyer_state_raw = (
            raw.get("Shipping Province")
            or raw.get("Shipping Province Name")
            or raw.get("Billing Province")
            or raw.get("Billing Province Name")
            or ""
        )
        buyer_name = (
            raw.get("Shipping Name") or raw.get("Billing Name") or raw.get("Email") or ""
        ).strip()

        entry: dict[str, object] = {
            "order_id": raw_name,
            "order_date": parse_date_safe(
                raw.get("Created at") or raw.get("Paid at") or raw.get("Order Date"),
                fallback_date,
            ),
            "financial_status": financial_status,
            "fulfillment_status": fulfillment_status,
            "cancelled_at": (
                parse_date_safe(cancelled_at_raw, fallback_date) if cancelled_at_raw else None
            ),
            "payment_mode": _detect_payment_mode(payment_gateway, financial_status, tags),
            "payment_gateway": payment_gateway,
            "buyer_name": buyer_name,
            "buyer_state": normalize_state_code(buyer_state_raw),
            "buyer_gstin": buyer_gstin,
            "subtotal": parse_decimal(raw.get("Subtotal"), ZERO),
            "shipping": parse_decimal(raw.get("Shipping"), ZERO),
            "discount_amount": parse_decimal(raw.get("Discount Amount"), ZERO),
            "taxes": parse_decimal(raw.get("Taxes"), ZERO),
            "total": parse_decimal(raw.get("Total"), ZERO),
            "currency": (raw.get("Currency") or "INR").strip().upper() or "INR",
            "notes": notes,
            "lines": [line_obj] if line_obj else [],
        }
        entries.append(entry)
        last_entry_by_key[key] = entry

    orders: list[ShopifyOrder] = []
    for entry in entries:
        lines_list = entry["lines"]
        assert isinstance(lines_list, list)
        orders.append(
            ShopifyOrder(
                order_id=str(entry["order_id"]),
                order_date=entry["order_date"],  # type: ignore[arg-type]
                financial_status=str(entry["financial_status"]),
                fulfillment_status=str(entry["fulfillment_status"]),
                cancelled_at=entry["cancelled_at"],  # type: ignore[arg-type]
                payment_mode=entry["payment_mode"],  # type: ignore[arg-type]
                payment_gateway=str(entry["payment_gateway"]),
                buyer_name=str(entry["buyer_name"]),
                buyer_state=str(entry["buyer_state"]),
                buyer_gstin=str(entry["buyer_gstin"]),
                subtotal=entry["subtotal"],  # type: ignore[arg-type]
                shipping=entry["shipping"],  # type: ignore[arg-type]
                discount_amount=entry["discount_amount"],  # type: ignore[arg-type]
                taxes=entry["taxes"],  # type: ignore[arg-type]
                total=entry["total"],  # type: ignore[arg-type]
                currency=str(entry["currency"]),
                lines=tuple(lines_list),
                notes=str(entry["notes"]),
            )
        )
    return orders
