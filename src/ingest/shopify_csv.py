"""Deterministic Shopify order CSV normalizer using exact Decimal fields."""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from io import StringIO
from typing import cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.ingest.sales_files import (
    AmountTooLargeError,
    SalesFileError,
    canonical_lookup,
    canonicalize_row,
    first_present_with_key,
    read_csv_rows,
    too_large_text,
)
from src.schema import (
    MAX_SAFE_MONEY,
    PaymentMode,
    ShopifyOrder,
    ShopifyOrderLine,
    ShopifyTaxLine,
)

ZERO = Decimal("0.00")
SHOPIFY_FILE_LABEL = "Shopify orders file"

try:
    IST_TZ: tzinfo = ZoneInfo("Asia/Kolkata")
except ZoneInfoNotFoundError:  # Windows Python without tzdata package installed
    IST_TZ = timezone(timedelta(hours=5, minutes=30), name="IST")

INVALID_ORDER_DATE_SENTINEL = date(1900, 1, 1)

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ISO_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:?\d{2})?$"
)
_PURE_INDIAN_DATE_FORMATS: tuple[str, ...] = (
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d-%b-%Y",
    "%d/%b/%Y",
    "%d-%B-%Y",
    "%d %b %Y",
    "%d %B %Y",
)
_INDIAN_DATE_FORMATS: tuple[str, ...] = (
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%d-%b-%Y",
    "%d/%b/%Y",
    "%d-%B-%Y",
    "%d %b %Y",
    "%d %B %Y",
)
_INDIAN_TIME_FORMATS: tuple[str, ...] = (
    "%H:%M",
    "%H:%M:%S",
    "%H:%M:%S.%f",
    "%I:%M %p",
    "%I:%M:%S %p",
    "%I:%M%p",
    "%I:%M:%S%p",
)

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


_PAYMENT_REFERENCE_SPLIT_PATTERN = re.compile(r"[,;+|\s]+")
_TAX_PERCENTAGE_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*%")
_CGST_SGST_UTGST_PATTERN = re.compile(r"\b(?:CGST|SGST|UTGST)\b", re.IGNORECASE)

SHOPIFY_KNOWN_COLUMNS: frozenset[str] = frozenset(
    {
        "Name",
        "Email",
        "Financial Status",
        "Paid at",
        "Fulfillment Status",
        "Fulfilled at",
        "Accepts Marketing",
        "Currency",
        "Subtotal",
        "Shipping",
        "Taxes",
        "Total",
        "Discount Code",
        "Discount Amount",
        "Shipping Method",
        "Created at",
        "Lineitem quantity",
        "Lineitem name",
        "Lineitem price",
        "Lineitem compare at price",
        "Lineitem sku",
        "Lineitem requires shipping",
        "Lineitem taxable",
        "Lineitem fulfillment status",
        "Billing Name",
        "Billing Street",
        "Billing City",
        "Billing Zip",
        "Billing Province",
        "Billing Country",
        "Billing Phone",
        "Shipping Name",
        "Shipping Street",
        "Shipping City",
        "Shipping Zip",
        "Shipping Province",
        "Shipping Country",
        "Shipping Phone",
        "Notes",
        "Note Attributes",
        "Cancelled at",
        "Payment Method",
        "Payment Reference",
        "Refunded Amount",
        "Vendor",
        "Outstanding Balance",
        "Employee",
        "Location",
        "Device ID",
        "Id",
        "Tags",
        "Risk Level",
        "Source",
        "Lineitem discount",
        "Tax 1 Name",
        "Tax 1 Value",
        "Tax 2 Name",
        "Tax 2 Value",
        "Tax 3 Name",
        "Tax 3 Value",
        "Tax 4 Name",
        "Tax 4 Value",
        "Tax 5 Name",
        "Tax 5 Value",
        "Phone",
        "Receipt Number",
        "Duties",
        "Billing Province Name",
        "Shipping Province Name",
        "Payment ID",
        "Payment Terms Name",
        "Next Payment Due At",
        "Payment References",
        "Order ID",
        "Product",
        "SKU",
        "HSN",
        "Lineitem hsn",
        "Payment Gateway",
        "Buyer GSTIN",
        "GSTIN",
        "Order Date",
        "Refund Amount",
    }
)

SHOPIFY_REQUIRED: tuple[tuple[str, ...], ...] = (
    ("Name", "Order ID", "Id"),
    ("Created at", "Paid at", "Order Date"),
    ("Taxes",),
    ("Total",),
)
_SHOPIFY_CANONICAL_HEADERS = canonical_lookup(SHOPIFY_KNOWN_COLUMNS)


def normalize_order_id(raw_id: str) -> str:
    """Normalize order identifiers (#1001, 1001, ' #1001 ') to canonical uppercase key."""
    return raw_id.strip().lstrip("#").strip().upper()


def normalize_country(raw: str) -> str:
    """Normalize country names to ISO-style codes (India aliases become 'IN')."""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    upper = cleaned.upper()
    if upper in {"IN", "IND", "INDIA", "BHARAT"}:
        return "IN"
    return upper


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
    if value.copy_abs() >= MAX_SAFE_MONEY:
        raise AmountTooLargeError(raw.strip())
    return value


def _parse_tz_token(tz_token: str) -> tzinfo:
    tz_text = tz_token.strip().upper()
    if tz_text in {"Z", "UTC", "GMT"}:
        return timezone.utc
    if tz_text == "IST":
        return IST_TZ
    match = re.fullmatch(r"([+-])(\d{2}):?(\d{2})", tz_text)
    if not match:
        raise ValueError(f"Unsupported timezone offset: {tz_token!r}")
    sign = 1 if match.group(1) == "+" else -1
    hours = int(match.group(2))
    minutes = int(match.group(3))
    if hours > 23 or minutes > 59:
        raise ValueError(f"Out-of-range timezone offset: {tz_token!r}")
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def parse_ist_date(raw: str | None) -> date:
    """Strictly parse ISO/Indian timestamps to an IST (Asia/Kolkata) calendar date.

    Rejects blank strings, US MM/DD/YYYY dates, impossible dates, and any trailing garbage.
    """
    if raw is None or not str(raw).strip():
        raise ValueError("Date/timestamp is blank.")
    token = str(raw).strip()

    # 1. Exact ISO calendar date.
    if _ISO_DATE_RE.fullmatch(token):
        return date.fromisoformat(token)

    # 2. Strict unambiguous Indian pure-date formats.
    for fmt in _PURE_INDIAN_DATE_FORMATS:
        try:
            return datetime.strptime(token, fmt).date()
        except ValueError:
            continue

    # 3. Normalize trailing timezone labels/spacing, then parse ISO-8601 datetime.
    normalized = re.sub(r"\s+(UTC|GMT)$", "+00:00", token, flags=re.IGNORECASE)
    normalized = re.sub(r"\s+IST$", "+05:30", normalized, flags=re.IGNORECASE)
    normalized = re.sub(r"\s+(?=(?:[Zz]|[+-]\d{2}:?\d{2})$)", "", normalized)
    if _ISO_DATETIME_RE.fullmatch(normalized):
        iso_token = normalized
        if iso_token.endswith(("Z", "z")):
            iso_token = iso_token[:-1] + "+00:00"
        dt = datetime.fromisoformat(iso_token)
        if dt.tzinfo is not None:
            return dt.astimezone(IST_TZ).date()
        return dt.date()

    # 4. Strict Indian date + time (24h or 12h AM/PM) with optional timezone suffix.
    body = token
    tz_token = ""
    label_match = re.search(r"\s+(UTC|GMT|IST)$", body, flags=re.IGNORECASE)
    if label_match:
        tz_token = label_match.group(1)
        body = body[: label_match.start()].strip()
    else:
        offset_match = re.search(r"\s*(Z|[+-]\d{2}:?\d{2})$", body, flags=re.IGNORECASE)
        if offset_match and ":" in body[: offset_match.start()]:
            tz_token = offset_match.group(1)
            body = body[: offset_match.start()].strip()

    compact_body = " ".join(body.split())
    for date_fmt in _INDIAN_DATE_FORMATS:
        for time_fmt in _INDIAN_TIME_FORMATS:
            full_fmt = f"{date_fmt} {time_fmt}"
            try:
                dt = datetime.strptime(compact_body, full_fmt)
            except ValueError:
                continue
            if tz_token:
                tz = _parse_tz_token(tz_token)
                return dt.replace(tzinfo=tz).astimezone(IST_TZ).date()
            return dt.date()

    raise ValueError(
        f"Unrecognized or malformed date/timestamp {raw!r}. "
        "Use ISO-8601, DD-MM-YYYY, DD/MM/YYYY, DD-Mon-YYYY, or a 24h/12h IST timestamp "
        "(US MM/DD/YYYY is rejected)."
    )


def parse_optional_ist_date(raw: str | None) -> date | None:
    """Parse an optional date/timestamp; blank/None returns None, malformed raises ValueError."""
    if raw is None or not str(raw).strip():
        return None
    return parse_ist_date(raw)


def parse_date_safe(raw: str | None, fallback: date | None = None) -> date:
    """Parse a date strictly: blank may use fallback, but non-blank invalid dates NEVER fall back."""
    if raw is None or not str(raw).strip():
        if fallback is not None:
            return fallback
        raise ValueError("Date/timestamp is blank.")
    return parse_ist_date(raw)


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


def _row_number(
    raw: Mapping[str, str | None],
    keys: tuple[str, ...],
    row_number: int,
    default: Decimal,
) -> Decimal:
    key, value = first_present_with_key(raw, *keys)
    if not key:
        return default
    try:
        return parse_decimal(value, default)
    except ValueError as exc:
        problem = "is too large" if isinstance(exc, AmountTooLargeError) else "is not a number"
        raise SalesFileError(
            f"Row {row_number} of the {SHOPIFY_FILE_LABEL}: '{value}' in the column "
            f"'{key}' {problem}. Fix it or export the file again.",
            code="BAD_VALUE",
            row=row_number,
            column=key,
        ) from exc


def _extract_tax_rate_pct(name: str) -> Decimal | None:
    matches = _TAX_PERCENTAGE_PATTERN.findall(name)
    if not matches:
        return None
    rate = Decimal(matches[-1])
    if _CGST_SGST_UTGST_PATTERN.search(name):
        rate = rate * Decimal("2")
    return rate if rate <= Decimal("100") else None


def _extract_payment_references(
    raw: Mapping[str, str | None],
) -> tuple[str, ...]:
    references: list[str] = []
    seen: set[str] = set()
    for field_name in ("Payment References", "Payment Reference", "Payment ID"):
        value = raw.get(field_name)
        if value is None:
            continue
        for token in _PAYMENT_REFERENCE_SPLIT_PATTERN.split(str(value)):
            if len(token) < 6 or token in seen:
                continue
            seen.add(token)
            references.append(token)
    return tuple(references)


def _tax_lines_from_row(
    raw: Mapping[str, str | None],
    row_number: int,
) -> tuple[ShopifyTaxLine, ...]:
    tax_lines: list[ShopifyTaxLine] = []
    for index in range(1, 6):
        name_key = f"Tax {index} Name"
        value_key = f"Tax {index} Value"
        name = str(raw.get(name_key) or "").strip()
        raw_value = raw.get(value_key)
        value_present = raw_value is not None and str(raw_value).strip() != ""
        if not name and not value_present:
            continue
        amount = _row_number(raw, (value_key,), row_number, ZERO)
        tax_lines.append(
            ShopifyTaxLine(
                name=name,
                rate_pct=_extract_tax_rate_pct(name),
                amount=amount,
            )
        )
    return tuple(tax_lines)


def _orders_from_rows(
    rows: Iterable[tuple[int, Mapping[str, str | None]]],
) -> list[ShopifyOrder]:
    entries: list[dict[str, object]] = []
    last_entry_by_key: dict[str, dict[str, object]] = {}

    for row_number, raw in rows:
        raw_name_text = str(raw.get("Name") or "").strip()
        raw_order_id_text = str(raw.get("Order ID") or "").strip()
        raw_id_text = str(raw.get("Id") or "").strip()
        raw_name = raw_name_text or raw_order_id_text or raw_id_text
        if not raw_name:
            continue
        key = normalize_order_id(raw_name)
        shopify_id = raw_id_text if (raw_name_text or raw_order_id_text) else ""

        line_name = str(raw.get("Lineitem name") or raw.get("Product") or "").strip()
        line_sku = str(raw.get("Lineitem sku") or raw.get("SKU") or "").strip()
        line_qty = _row_number(
            raw, ("Lineitem quantity",), row_number, Decimal("1")
        )
        line_price = _row_number(raw, ("Lineitem price",), row_number, ZERO)
        line_discount = _row_number(raw, ("Lineitem discount",), row_number, ZERO)
        if (line_qty * line_price).copy_abs() >= MAX_SAFE_MONEY:
            price_text = str(raw.get("Lineitem price") or "").strip()
            raise SalesFileError(
                f"Row {row_number} of the {SHOPIFY_FILE_LABEL}: quantity times "
                + too_large_text(price_text, "Lineitem price"),
                code="BAD_VALUE",
                row=row_number,
                column="Lineitem price",
            )
        line_hsn = str(raw.get("HSN") or raw.get("Lineitem hsn") or "").strip()
        line_taxable = {"true": True, "false": False}.get(
            str(raw.get("Lineitem taxable") or "").strip().lower()
        )

        line_obj = (
            ShopifyOrderLine(
                sku=line_sku,
                title=line_name,
                quantity=line_qty,
                unit_price=line_price,
                line_discount=line_discount,
                hsn_code=line_hsn,
                taxable=line_taxable,
            )
            if (line_name or line_sku)
            else None
        )

        raw_financial = str(raw.get("Financial Status") or "").strip()
        raw_total = str(raw.get("Total") or "").strip()
        is_continuation_row = key in last_entry_by_key and not raw_financial and not raw_total

        if is_continuation_row:
            if line_obj is not None:
                lines_list = last_entry_by_key[key]["lines"]
                if not isinstance(lines_list, list):
                    raise TypeError("Shopify order entry 'lines' must be a list.")
                lines_list.append(line_obj)
            continue

        financial_status = raw_financial.lower()
        fulfillment_status = str(raw.get("Fulfillment Status") or "").strip().lower()
        cancelled_at_raw = str(raw.get("Cancelled at") or "").strip()
        if cancelled_at_raw and not fulfillment_status:
            fulfillment_status = "cancelled"

        payment_gateway = str(
            raw.get("Payment Method") or raw.get("Payment Gateway") or ""
        ).strip()
        tags = str(raw.get("Tags") or "").strip()
        notes = str(raw.get("Notes") or "").strip()
        note_attrs = str(raw.get("Note Attributes") or "").strip()
        explicit_gstin = str(raw.get("Buyer GSTIN") or raw.get("GSTIN") or "").strip()

        buyer_gstin = extract_gstin_from_text(explicit_gstin, note_attrs, notes, tags)

        shipping_country_raw = str(raw.get("Shipping Country") or "")
        shipping_province_raw = str(raw.get("Shipping Province") or "")
        shipping_province_name_raw = str(raw.get("Shipping Province Name") or "")
        if not (
            shipping_country_raw.strip()
            or shipping_province_raw.strip()
            or shipping_province_name_raw.strip()
        ):
            country = normalize_country(str(raw.get("Billing Country") or ""))
        else:
            country = normalize_country(shipping_country_raw)

        buyer_state_raw = (
            raw.get("Shipping Province")
            or raw.get("Shipping Province Name")
            or raw.get("Billing Province")
            or raw.get("Billing Province Name")
            or ""
        )
        buyer_state = normalize_state_code(str(buyer_state_raw))
        if country and country != "IN":
            buyer_state = ""

        buyer_name = str(
            raw.get("Shipping Name") or raw.get("Billing Name") or raw.get("Email") or ""
        ).strip()

        raw_order_date = ""
        for date_key in ("Created at", "Paid at", "Order Date"):
            candidate = raw.get(date_key)
            if candidate is not None and str(candidate).strip():
                raw_order_date = str(candidate).strip()
                break
        date_parse_error = ""
        order_date_valid = True
        try:
            order_date = parse_ist_date(raw_order_date)
        except ValueError as exc:
            order_date = INVALID_ORDER_DATE_SENTINEL
            order_date_valid = False
            date_parse_error = f"Created at={raw_order_date!r}: {exc}"

        cancelled_at: date | None = None
        if cancelled_at_raw:
            try:
                cancelled_at = parse_ist_date(cancelled_at_raw)
            except ValueError as exc:
                cancelled_at = None
                order_date_valid = False
                cancelled_err = f"Cancelled at={cancelled_at_raw!r}: {exc}"
                date_parse_error = (
                    f"{date_parse_error}; {cancelled_err}" if date_parse_error else cancelled_err
                )

        if raw.get("Refunded Amount") is not None:
            refunded_keys: tuple[str, ...] = ("Refunded Amount",)
        elif raw.get("Refund Amount") is not None:
            refunded_keys = ("Refund Amount",)
        else:
            refunded_keys = ()
        refunded_amount = (
            _row_number(raw, refunded_keys, row_number, ZERO) if refunded_keys else ZERO
        )

        payment_references = _extract_payment_references(raw)
        tax_lines = _tax_lines_from_row(raw, row_number)

        entry: dict[str, object] = {
            "order_id": raw_name,
            "order_date": order_date,
            "order_date_valid": order_date_valid,
            "raw_order_date": raw_order_date,
            "date_parse_error": date_parse_error,
            "financial_status": financial_status,
            "fulfillment_status": fulfillment_status,
            "cancelled_at": cancelled_at,
            "payment_mode": _detect_payment_mode(payment_gateway, financial_status, tags),
            "payment_gateway": payment_gateway,
            "buyer_name": buyer_name,
            "buyer_state": buyer_state,
            "buyer_gstin": buyer_gstin,
            "shopify_id": shopify_id,
            "shipping_country": country,
            "payment_references": payment_references,
            "tax_lines": tax_lines,
            "subtotal": _row_number(raw, ("Subtotal",), row_number, ZERO),
            "shipping": _row_number(raw, ("Shipping",), row_number, ZERO),
            "discount_amount": _row_number(raw, ("Discount Amount",), row_number, ZERO),
            "taxes": _row_number(raw, ("Taxes",), row_number, ZERO),
            "total": _row_number(raw, ("Total",), row_number, ZERO),
            "refunded_amount": refunded_amount,
            "currency": str(raw.get("Currency") or "INR").strip().upper() or "INR",
            "notes": notes,
            "lines": [line_obj] if line_obj else [],
        }
        entries.append(entry)
        last_entry_by_key[key] = entry

    orders: list[ShopifyOrder] = []
    for entry in entries:
        lines_list = entry["lines"]
        if not isinstance(lines_list, list):
            raise TypeError("Shopify order entry 'lines' must be a list.")
        orders.append(
            ShopifyOrder(
                order_id=str(entry["order_id"]),
                order_date=entry["order_date"],  # type: ignore[arg-type]
                order_date_valid=bool(entry["order_date_valid"]),
                raw_order_date=str(entry["raw_order_date"]),
                date_parse_error=str(entry["date_parse_error"]),
                financial_status=str(entry["financial_status"]),
                fulfillment_status=str(entry["fulfillment_status"]),
                cancelled_at=entry["cancelled_at"],  # type: ignore[arg-type]
                payment_mode=entry["payment_mode"],  # type: ignore[arg-type]
                payment_gateway=str(entry["payment_gateway"]),
                buyer_name=str(entry["buyer_name"]),
                buyer_state=str(entry["buyer_state"]),
                buyer_gstin=str(entry["buyer_gstin"]),
                shopify_id=str(entry["shopify_id"]),
                shipping_country=str(entry["shipping_country"]),
                payment_references=cast(tuple[str, ...], entry["payment_references"]),
                tax_lines=cast(tuple[ShopifyTaxLine, ...], entry["tax_lines"]),
                subtotal=entry["subtotal"],  # type: ignore[arg-type]
                shipping=entry["shipping"],  # type: ignore[arg-type]
                discount_amount=entry["discount_amount"],  # type: ignore[arg-type]
                taxes=entry["taxes"],  # type: ignore[arg-type]
                total=entry["total"],  # type: ignore[arg-type]
                refunded_amount=entry["refunded_amount"],  # type: ignore[arg-type]
                currency=str(entry["currency"]),
                lines=tuple(lines_list),
                notes=str(entry["notes"]),
            )
        )
    return orders


def read_shopify_orders(csv_text: str) -> list[ShopifyOrder]:
    """Strictly validate and parse a Shopify orders export CSV."""
    rows = read_csv_rows(
        csv_text,
        file_label=SHOPIFY_FILE_LABEL,
        known_columns=SHOPIFY_KNOWN_COLUMNS,
        required=SHOPIFY_REQUIRED,
    )
    orders = _orders_from_rows(rows)
    if not orders:
        raise SalesFileError(
            "The Shopify orders file has no orders in it. Choose the right dates in "
            "Shopify and export again.",
            code="NO_ORDERS",
        )
    return orders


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

    _ = default_date  # preserved for API compatibility; invalid dates never silently fall back
    reader = csv.DictReader(StringIO(csv_text.lstrip("\ufeff")))
    return _orders_from_rows(
        (
            (reader.line_num, canonicalize_row(raw, _SHOPIFY_CANONICAL_HEADERS))
            for raw in reader
        )
    )
