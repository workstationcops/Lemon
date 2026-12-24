"""Deterministic Amazon & Flipkart marketplace CSV/TSV parsers (exact Decimal only).

Zero AI/HTTP imports, zero float() calls, and zero float literals. Every monetary field is
parsed as a finite exact Decimal and every date/timestamp is resolved strictly in IST
(Asia/Kolkata, UTC+05:30).
"""

from __future__ import annotations

import csv
import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from decimal import Decimal, InvalidOperation
from io import StringIO
from typing import Any

from src.engine.gst import GST_STATE_PREFIX_MAP, VALID_STATE_CODES, validate_gstin
from src.ingest.sales_files import AmountTooLargeError, too_large_text
from src.ingest.shopify_csv import (
    IST_TZ,
    normalize_order_id,
    normalize_state_code,
    parse_ist_date,
)
from src.schema import (
    MAX_SAFE_MONEY,
    AmazonMTRParseResult,
    AmazonMTRRow,
    AmazonSettlementParseResult,
    AmazonSettlementRow,
    ChannelOperatingModel,
    FlipkartSalesParseResult,
    FlipkartSalesRow,
    FlipkartSettlementParseResult,
    FlipkartSettlementRow,
    MultiChannelOrderLine,
    ReconciliationException,
    SafeEndState,
    SalesChannel,
    TriageBucket,
)

ZERO = Decimal("0.00")
# Columns that hold an amount or a quantity, in any of the four layouts.
_AMOUNT_FIELDS = frozenset(
    """quantity invoice_amount taxable_value total_tax cgst sgst utgst igst cess tcs_cgst
    tcs_sgst tcs_utgst tcs_igst total_amount amount product_sales product_sales_tax selling_fees
    fba_fees other_transaction_fees gst_on_fees tcs tds shipping_credits shipping_credits_tax
    gift_wrap_credits giftwrap_credits_tax promotional_rebates promotional_rebates_tax other total
    final_invoice_amount tds_194o_amount marketplace_fee commission fixed_fee collection_fee
    shipping_fee reverse_shipping_fee marketplace_fee_gst bank_settlement_value order_item_value
    tds_194o""".split()
)
MAX_MARKETPLACE_CSV_BYTES = 10 * 1024 * 1024
MONEY_TOLERANCE = Decimal("0.02")
TAX_COMPONENT_TOLERANCE = Decimal("0.05")
MAX_HEADER_SCAN_NON_EMPTY_ROWS = 25

_NUMERIC_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")
_CURRENCY_TOKEN_RE = re.compile(r"(?:\u20b9|\binr\b|\brs\.?)", re.IGNORECASE)
_SEPARATOR_RE = re.compile(r"^[\s\-=_~*]+$")
_SUMMARY_CELL_RE = re.compile(
    r"^(?:grand\s+total|sub\s*total|subtotal|total|totals|transaction\s+total|report\s+total)$",
    re.IGNORECASE,
)
_DOT_DATE_PREFIX_RE = re.compile(r"^\d{1,2}\.\d{1,2}\.\d{4}(?:\s|$)")
_DOT_DATE_TIME_RE = re.compile(
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?(?:\s*(?:(Z|UTC|GMT|IST)|([+-]\d{2}:?\d{2})))?$",
    re.IGNORECASE,
)


def _hard_exception(
    source: str,
    code: str,
    narration: str,
    *,
    amount_diff: Decimal = ZERO,
    metadata: dict[str, Any] | None = None,
) -> ReconciliationException:
    return ReconciliationException(
        source=source,
        code=code,
        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
        bucket=TriageBucket.A,
        amount_diff=amount_diff,
        narration=f"{code}: {narration}",
        metadata=metadata or {},
    )


def _review_exception(
    source: str,
    code: str,
    narration: str,
    *,
    amount_diff: Decimal = ZERO,
    metadata: dict[str, Any] | None = None,
) -> ReconciliationException:
    return ReconciliationException(
        source=source,
        code=code,
        severity=SafeEndState.NEEDS_REVIEW,
        bucket=TriageBucket.C,
        amount_diff=amount_diff,
        narration=f"{code}: {narration}",
        metadata=metadata or {},
    )


def _safe_end_state(exceptions: list[ReconciliationException]) -> SafeEndState:
    if any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exceptions):
        return SafeEndState.HARD_INTEGRITY_BLOCK
    if any(ex.severity == SafeEndState.NEEDS_REVIEW for ex in exceptions):
        return SafeEndState.NEEDS_REVIEW
    return SafeEndState.AUTO_VERIFIED


def _prepare_csv_text(csv_text: str) -> str:
    if not isinstance(csv_text, str):
        raise ValueError("Marketplace CSV text must be a string.")
    if len(csv_text.encode("utf-8")) > MAX_MARKETPLACE_CSV_BYTES:
        raise ValueError(
            "Marketplace CSV exceeds maximum allowed size of 10 MB."
        )
    stripped = csv_text.lstrip("\ufeff")
    if not stripped.strip():
        raise ValueError("Marketplace CSV text is empty or whitespace-only.")
    return stripped


def _normalize_header(cell: str) -> str:
    """Normalize marketplace CSV headers (case/punctuation/parenthetical notes insensitive)."""
    s = (cell or "").replace("\u00a0", " ").lower()
    s = s.replace("\u20b9", " ")
    s = re.sub(r"\([^)]*\)", " ", s)
    s = s.replace("'", " ").replace("\u2019", " ")
    s = re.sub(r"[_/\-\.:]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _aliases(*names: str) -> frozenset[str]:
    return frozenset(_normalize_header(name) for name in names)


def _map_headers(keys: list[str], alias_groups: dict[str, frozenset[str]]) -> dict[str, int]:
    lookup: dict[str, str] = {}
    for field, names in alias_groups.items():
        for name in names:
            lookup.setdefault(name, field)
    mapping: dict[str, int] = {}
    for idx, key in enumerate(keys):
        if not key:
            continue
        matched_field = lookup.get(key)
        if matched_field is not None and matched_field not in mapping:
            mapping[matched_field] = idx
    return mapping


def _names(*names: str) -> tuple[str, ...]:
    """Header names for one field, best first."""
    return tuple(_normalize_header(name) for name in names)


def _map_headers_best_first(
    keys: list[str], name_groups: dict[str, tuple[str, ...]]
) -> dict[str, int]:
    """Like _map_headers, but a file with two usable columns gives the better one, not the first."""
    mapping: dict[str, int] = {}
    used: set[int] = set()
    for field, names in name_groups.items():
        for name in names:
            idx = next((i for i, key in enumerate(keys) if key == name and i not in used), None)
            if idx is not None:
                mapping[field] = idx
                used.add(idx)
                break
    return mapping


def _is_empty_row(row: list[str]) -> bool:
    return not any((c or "").strip() for c in row)


def _is_separator_row(row: list[str]) -> bool:
    non_empty = [c.strip() for c in row if c and c.strip()]
    return bool(non_empty) and all(_SEPARATOR_RE.fullmatch(c) is not None for c in non_empty)


def _is_summary_or_separator_row(row: list[str]) -> bool:
    if _is_empty_row(row):
        return True
    if _is_separator_row(row):
        return True
    for cell in row:
        text = re.sub(r"\s+", " ", (cell or "").strip().lower())
        if not text:
            continue
        if _SUMMARY_CELL_RE.fullmatch(text):
            return True
        if text.startswith("grand total"):
            return True
        if text.startswith("total:") or text.startswith("total -"):
            return True
    return False


def _cell(row: list[str], idx: int | None) -> str:
    if idx is None or idx < 0 or idx >= len(row):
        return ""
    return (row[idx] or "").replace("\u00a0", " ").strip()


def _read_rows(text: str, delimiter: str) -> list[list[str]]:
    try:
        return list(csv.reader(StringIO(text), delimiter=delimiter))
    except csv.Error as exc:
        raise ValueError(f"Malformed marketplace CSV/TSV: {exc}") from exc


def _locate_header(
    text: str,
    recognizer: Any,
) -> tuple[str, int, list[list[str]], list[str], dict[str, Any]]:
    """Locate the real header row within the first 25 non-empty rows, trying tab and comma."""
    best: tuple[int, int, str, int, list[list[str]], list[str], dict[str, Any]] | None = None
    for delimiter in ("\t", ","):
        rows = _read_rows(text, delimiter)
        non_empty_seen = 0
        for row_idx, row in enumerate(rows):
            if _is_empty_row(row):
                continue
            non_empty_seen += 1
            if non_empty_seen > MAX_HEADER_SCAN_NON_EMPTY_ROWS:
                break
            keys = [_normalize_header(c) for c in row]
            info = recognizer(keys)
            if info is not None:
                width = sum(1 for k in keys if k)
                candidate = (non_empty_seen, -width, delimiter, row_idx, rows, keys, info)
                if best is None:
                    best = candidate
                else:
                    if (candidate[0], candidate[1]) < (best[0], best[1]):
                        best = candidate
                break
    if best is None:
        raise ValueError(
            "Could not find a recognizable marketplace header row within the first 25 non-empty rows."
        )
    delimiter, header_idx, rows, keys, info = best[2], best[3], best[4], best[5], best[6]
    return delimiter, header_idx, rows, keys, info


def _refuse_too_large(raw: str, number: str) -> None:
    """Also catches forms such as 1e400, which are not accepted as numbers at all."""
    try:
        value = Decimal(number)
    except InvalidOperation:
        return
    if value.is_finite() and value.copy_abs() >= MAX_SAFE_MONEY:
        raise AmountTooLargeError(str(raw).replace("\u00a0", " ").strip())


def _bad_amount_text(
    exc: ValueError,
    header: list[str],
    row: list[str],
    columns: dict[str, int],
    row_number: int,
    otherwise: str,
) -> str:
    """Say which cell is too large; other bad amounts keep the sentence ``otherwise``."""
    if not isinstance(exc, AmountTooLargeError):
        return f"Row {row_number} {otherwise}: {exc}"
    column = next(
        (
            _cell(header, index)
            for field, index in columns.items()
            if field in _AMOUNT_FIELDS and _cell(row, index) == exc.value
        ),
        "",
    )
    return f"Row {row_number}: " + too_large_text(exc.value, column)


def _parse_money(raw: str | None, *, default: Decimal = ZERO) -> Decimal:
    """Strictly parse exact Decimal money (accounting parentheses, currency prefixes rejected if bad)."""
    if raw is None:
        return default
    s = str(raw).replace("\u00a0", " ").strip()
    if not s:
        return default
    s = s.replace("\u2212", "-")
    negative_parentheses = False
    if s.startswith("(") and s.endswith(")"):
        negative_parentheses = True
        s = s[1:-1].strip()
    s = _CURRENCY_TOKEN_RE.sub("", s)
    s = s.replace(",", "").replace(" ", "")
    _refuse_too_large(raw, s)
    if not s or s in {"+", "-"} or _NUMERIC_RE.fullmatch(s) is None:
        raise ValueError(f"Invalid marketplace monetary value: {raw!r}")
    try:
        value = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid marketplace Decimal value: {raw!r}") from exc
    if not value.is_finite():
        raise ValueError(f"Non-finite marketplace monetary value: {raw!r}")
    if negative_parentheses:
        value = -abs(value)
    return value


def _parse_quantity(raw: str | None, *, default: Decimal = Decimal("0")) -> Decimal:
    if raw is None:
        return default
    s = str(raw).replace("\u00a0", " ").strip()
    if not s:
        return default
    s = s.replace(",", "")
    _refuse_too_large(raw, s)
    if _NUMERIC_RE.fullmatch(s) is None:
        raise ValueError(f"Invalid marketplace quantity: {raw!r}")
    try:
        value = Decimal(s)
    except InvalidOperation as exc:
        raise ValueError(f"Invalid marketplace quantity Decimal: {raw!r}") from exc
    if not value.is_finite():
        raise ValueError(f"Non-finite marketplace quantity: {raw!r}")
    return value


def _parse_tz_token(token: str) -> tzinfo:
    t = token.strip().upper()
    if t in {"Z", "UTC", "GMT"}:
        return timezone.utc
    if t == "IST":
        return IST_TZ
    match = re.fullmatch(r"([+-])(\d{2}):?(\d{2})", t)
    if not match:
        raise ValueError(f"Unsupported marketplace timezone offset: {token!r}")
    sign = 1 if match.group(1) == "+" else -1
    hours = int(match.group(2))
    minutes = int(match.group(3))
    if hours > 23 or minutes > 59:
        raise ValueError(f"Out-of-range marketplace timezone offset: {token!r}")
    return timezone(sign * timedelta(hours=hours, minutes=minutes))


def parse_marketplace_ist_date(raw: str | None) -> date:
    """Strict IST date parser for Amazon/Flipkart (dot-Indian formats + shopify ISO/Indian parser)."""
    if raw is None or not str(raw).strip():
        raise ValueError("Marketplace date/timestamp is blank.")
    token = str(raw).replace("\u00a0", " ").strip()
    if _DOT_DATE_PREFIX_RE.match(token):
        date_part, _, remainder = token.partition(" ")
        try:
            parsed_date = datetime.strptime(date_part, "%d.%m.%Y").date()
        except ValueError as exc:
            raise ValueError(f"Invalid DD.MM.YYYY marketplace date: {raw!r}") from exc
        if not remainder.strip():
            return parsed_date
        match = _DOT_DATE_TIME_RE.fullmatch(remainder.strip())
        if not match:
            raise ValueError(
                f"Unrecognized dot-separated Indian timestamp format: {raw!r}"
            )
        hour = int(match.group(1))
        minute = int(match.group(2))
        second = int(match.group(3) or "0")
        try:
            naive_dt = datetime(
                parsed_date.year,
                parsed_date.month,
                parsed_date.day,
                hour,
                minute,
                second,
            )
        except ValueError as exc:
            raise ValueError(f"Invalid marketplace time value: {raw!r}") from exc
        tz_token = match.group(4) or match.group(5)
        if tz_token:
            tz = _parse_tz_token(tz_token)
            return naive_dt.replace(tzinfo=tz).astimezone(IST_TZ).date()
        return naive_dt.date()
    return parse_ist_date(token)


def parse_marketplace_optional_ist_date(raw: str | None) -> date | None:
    if raw is None or not str(raw).strip():
        return None
    return parse_marketplace_ist_date(raw)


def _resolve_state(raw_state: str, gstin: str = "") -> str:
    cleaned = " ".join(
        (raw_state or "").replace("\u00a0", " ").strip().upper().replace("&", "AND").split()
    )
    if cleaned in GST_STATE_PREFIX_MAP:
        return GST_STATE_PREFIX_MAP[cleaned][0]
    if cleaned:
        return normalize_state_code(cleaned)
    g = (gstin or "").strip().upper()
    if len(g) >= 2 and g[:2] in GST_STATE_PREFIX_MAP:
        return GST_STATE_PREFIX_MAP[g[:2]][0]
    return ""


# ---------------------------------------------------------------------------
# Amazon MTR (Merchant Tax Report) parser
# ---------------------------------------------------------------------------

_AMZ_MTR_ALIAS_GROUPS: dict[str, frozenset[str]] = {
    "seller_gstin": _aliases("Seller GSTIN", "GSTIN of Seller"),
    "invoice_number": _aliases("Invoice Number", "Invoice No", "Invoice ID"),
    "invoice_date": _aliases("Invoice Date"),
    "transaction_type": _aliases("Transaction Type"),
    "order_id": _aliases("Order ID", "Amazon Order ID", "Order Id"),
    "order_date": _aliases("Order Date"),
    "shipment_id": _aliases("Shipment ID", "Shipment Id"),
    "sku": _aliases("SKU", "Seller SKU", "SKU ID"),
    "hsn_code": _aliases("HSN/SAC", "HSN Code", "HSN", "HSN/SAC Code"),
    "quantity": _aliases("Quantity", "Qty"),
    "warehouse_id": _aliases("Warehouse ID", "Warehouse Id"),
    "ship_from_state": _aliases(
        "Ship From State", "Warehouse State", "Ship From State or Union Territory"
    ),
    "ship_to_state": _aliases(
        "Ship To State",
        "Bill To State",
        "Place of Supply",
        "Ship To State or Union Territory",
    ),
    "buyer_gstin": _aliases(
        "Customer Bill To GSTID",
        "Customer Bill To GSTIN",
        "Buyer GSTIN",
        "Customer GSTIN",
        "GSTIN of Buyer",
    ),
    "invoice_amount": _aliases("Invoice Amount"),
    "taxable_value": _aliases(
        "Tax Exclusive Gross",
        "Taxable Value",
        "Principal Amount Basis",
        "Tax Exclusive Gross Amount",
    ),
    "total_tax": _aliases("Total Tax Amount", "Total Tax"),
    "cgst": _aliases("CGST Tax", "CGST"),
    "sgst": _aliases("SGST Tax", "SGST"),
    "utgst": _aliases("UTGST Tax", "UTGST"),
    "igst": _aliases("IGST Tax", "IGST"),
    "cess": _aliases("Compensatory Cess Tax", "Cess Tax", "Compensatory Cess"),
    "credit_note_no": _aliases("Credit Note No", "Credit Note Number", "Credit Note No."),
    "credit_note_date": _aliases("Credit Note Date"),
    "tcs_cgst": _aliases("TCS CGST Amount", "TCS CGST"),
    "tcs_sgst": _aliases("TCS SGST Amount", "TCS SGST"),
    "tcs_utgst": _aliases("TCS UTGST Amount", "TCS UTGST"),
    "tcs_igst": _aliases("TCS IGST Amount", "TCS IGST"),
}


def _amazon_mtr_header(keys: list[str]) -> dict[str, int] | None:
    mapping = _map_headers(keys, _AMZ_MTR_ALIAS_GROUPS)
    if "invoice_date" not in mapping or "taxable_value" not in mapping:
        return None
    if not any(k in mapping for k in ("order_id", "invoice_number", "transaction_type", "sku")):
        return None
    return mapping


def _is_mtr_free_replacement(txn_key: str) -> bool:
    compact = txn_key.replace(" ", "")
    return "free" in txn_key and "replacement" in txn_key or compact == "freereplacement"


def parse_amazon_mtr_csv(
    csv_text: str, *, report_type: str = "auto"
) -> AmazonMTRParseResult:
    """Parse Amazon India MTR (B2B/B2C) CSV/TSV with strict Decimal and IST dates."""
    source = "amazon_mtr_parser"
    text = _prepare_csv_text(csv_text)
    _, header_idx, rows, _, raw_mapping = _locate_header(text, _amazon_mtr_header)
    if not isinstance(raw_mapping, dict):
        raise TypeError("Amazon MTR header mapping must be a dict.")
    idx: dict[str, int] = raw_mapping

    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []
    parsed_rows: list[AmazonMTRRow] = []

    b2b_row_count = 0
    b2c_row_count = 0
    shipment_rows = 0
    refund_rows = 0
    cancelled_rows_skipped = 0
    free_replacement_rows_skipped = 0
    gross_taxable_value = ZERO
    returns_taxable_value = ZERO
    net_cgst = ZERO
    net_sgst = ZERO
    net_igst = ZERO
    net_cess = ZERO
    net_total_tax = ZERO
    tcs_reported_in_mtr = ZERO

    for row_number, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        if _is_summary_or_separator_row(row):
            continue

        invoice_date_raw = _cell(row, idx.get("invoice_date"))
        order_date_raw = _cell(row, idx.get("order_date"))
        credit_note_date_raw = _cell(row, idx.get("credit_note_date"))
        try:
            invoice_date = parse_marketplace_ist_date(invoice_date_raw)
            order_date = parse_marketplace_optional_ist_date(order_date_raw)
            credit_note_date = parse_marketplace_optional_ist_date(credit_note_date_raw)
        except ValueError as exc:
            msg = f"Row {row_number} has malformed date: {exc}"
            exceptions.append(
                _hard_exception(
                    source,
                    "INVALID_MARKETPLACE_ROW_DATE",
                    msg,
                    metadata={
                        "row_number": row_number,
                        "invoice_date": invoice_date_raw,
                        "order_date": order_date_raw,
                        "credit_note_date": credit_note_date_raw,
                    },
                )
            )
            continue

        total_tax_raw_text = _cell(row, idx.get("total_tax"))
        try:
            taxable_raw = _parse_money(_cell(row, idx.get("taxable_value")))
            cgst_raw = _parse_money(_cell(row, idx.get("cgst")))
            sgst_raw = _parse_money(_cell(row, idx.get("sgst")))
            utgst_raw = _parse_money(_cell(row, idx.get("utgst")))
            igst_raw = _parse_money(_cell(row, idx.get("igst")))
            cess_raw = _parse_money(_cell(row, idx.get("cess")))
            reported_total_tax_raw = _parse_money(total_tax_raw_text)
            invoice_amount_raw = _parse_money(_cell(row, idx.get("invoice_amount")))
            quantity_value = _parse_quantity(_cell(row, idx.get("quantity")))
            tcs_raw_components = (
                _parse_money(_cell(row, idx.get("tcs_cgst"))),
                _parse_money(_cell(row, idx.get("tcs_sgst"))),
                _parse_money(_cell(row, idx.get("tcs_utgst"))),
                _parse_money(_cell(row, idx.get("tcs_igst"))),
            )
        except ValueError as exc:
            msg = _bad_amount_text(exc, rows[header_idx], row, idx, row_number, "has malformed amount/quantity")
            exceptions.append(
                _hard_exception(
                    source,
                    "INVALID_MARKETPLACE_ROW_AMOUNT",
                    msg,
                    metadata={"row_number": row_number},
                )
            )
            continue

        txn_raw = _cell(row, idx.get("transaction_type")).strip().lower()
        txn_key = re.sub(r"[\s_\-]+", " ", txn_raw).strip() or "shipment"

        combined_sgst_raw = sgst_raw + utgst_raw
        comp_cgst_abs = abs(cgst_raw)
        comp_sgst_abs = abs(combined_sgst_raw)
        comp_igst_abs = abs(igst_raw)
        comp_cess_abs = abs(cess_raw)
        component_sum_abs = comp_cgst_abs + comp_sgst_abs + comp_igst_abs + comp_cess_abs
        has_component_cols = any(
            k in idx for k in ("cgst", "sgst", "utgst", "igst", "cess")
        )
        if (comp_cgst_abs > ZERO or comp_sgst_abs > ZERO) and comp_igst_abs > ZERO:
            msg = (
                f"Row {row_number}: both intra-state CGST/SGST and inter-state IGST are "
                "present on the same invoice line, which is illegal under Indian GST."
            )
            exceptions.append(
                _review_exception(
                    source,
                    "CONFLICTING_GST_TAX_HEADS",
                    msg,
                    amount_diff=ZERO,
                    metadata={"row_number": row_number},
                )
            )
            warnings.append(f"CONFLICTING_GST_TAX_HEADS: {msg}")
        has_total_tax_value = bool(total_tax_raw_text.strip())
        resolved_total_tax_abs = (
            abs(reported_total_tax_raw) if has_total_tax_value else component_sum_abs
        )
        if has_total_tax_value and has_component_cols:
            diff = abs(abs(reported_total_tax_raw) - component_sum_abs)
            if diff > TAX_COMPONENT_TOLERANCE:
                msg = (
                    f"Row {row_number}: reported total tax Rs {abs(reported_total_tax_raw)} "
                    f"differs from CGST+SGST+IGST+Cess Rs {component_sum_abs} by Rs {diff}."
                )
                exceptions.append(
                    _review_exception(
                        source,
                        "MTR_TAX_COMPONENT_MISMATCH",
                        msg,
                        amount_diff=diff,
                        metadata={"row_number": row_number},
                    )
                )
                warnings.append(f"MTR_TAX_COMPONENT_MISMATCH: {msg}")

        taxable_abs = abs(taxable_raw)
        tcs_abs = sum((abs(v) for v in tcs_raw_components), ZERO)

        if _is_mtr_free_replacement(txn_key):
            if taxable_abs == ZERO and resolved_total_tax_abs == ZERO:
                free_replacement_rows_skipped += 1
                continue
            msg = (
                f"Row {row_number}: FreeReplacement row carries non-zero taxable "
                f"Rs {taxable_abs} or tax Rs {resolved_total_tax_abs} and was excluded."
            )
            exceptions.append(
                _review_exception(
                    source,
                    "MTR_NONZERO_FREE_REPLACEMENT",
                    msg,
                    amount_diff=taxable_abs + resolved_total_tax_abs,
                    metadata={"row_number": row_number},
                )
            )
            warnings.append(f"MTR_NONZERO_FREE_REPLACEMENT: {msg}")
            continue

        is_refund = (
            txn_key in {"refund", "return", "credit note"}
            or txn_key.startswith("refund")
            or txn_key.startswith("return")
            or txn_key.startswith("credit note")
        )
        is_cancel = txn_key in {"cancel", "cancellation"} or txn_key.startswith("cancel")
        is_shipment = (
            txn_key in {"shipment", "sale"}
            or txn_key.startswith("shipment")
            or txn_key.startswith("sale")
        )

        if is_cancel:
            if taxable_abs == ZERO and resolved_total_tax_abs == ZERO:
                cancelled_rows_skipped += 1
                continue
            sign = Decimal("-1")
            row_txn_type = "cancel"
            refund_rows += 1
            returns_taxable_value += taxable_abs
        elif is_refund:
            sign = Decimal("-1")
            row_txn_type = "refund"
            refund_rows += 1
            returns_taxable_value += taxable_abs
        elif is_shipment:
            sign = Decimal("1")
            row_txn_type = "shipment"
            shipment_rows += 1
            gross_taxable_value += taxable_abs
        else:
            msg = (
                f"Row {row_number}: unrecognized MTR Transaction Type '{txn_raw}'. "
                "Treated provisionally as a shipment requiring review."
            )
            exceptions.append(
                _review_exception(
                    source,
                    "UNKNOWN_MTR_TRANSACTION_TYPE",
                    msg,
                    amount_diff=taxable_abs,
                    metadata={"row_number": row_number, "transaction_type": txn_raw},
                )
            )
            warnings.append(f"UNKNOWN_MTR_TRANSACTION_TYPE: {msg}")
            sign = Decimal("1")
            row_txn_type = "shipment"
            shipment_rows += 1
            gross_taxable_value += taxable_abs

        buyer_gstin = _cell(row, idx.get("buyer_gstin")).strip().upper()
        if buyer_gstin and not validate_gstin(buyer_gstin).valid:
            msg = (
                f"Row {row_number}: the buyer's GST number {buyer_gstin} is not right. Ask the "
                "buyer for the correct one."
            )
            exceptions.append(
                _review_exception(
                    source,
                    "INVALID_MARKETPLACE_BUYER_GSTIN",
                    msg,
                    amount_diff=ZERO,
                    metadata={"row_number": row_number, "buyer_gstin": buyer_gstin},
                )
            )
            warnings.append(f"INVALID_MARKETPLACE_BUYER_GSTIN: {msg}")
        segment = "B2B" if buyer_gstin else "B2C"
        if segment == "B2B":
            b2b_row_count += 1
        else:
            b2c_row_count += 1

        seller_gstin = _cell(row, idx.get("seller_gstin")).strip().upper()
        ship_from_raw = _cell(row, idx.get("ship_from_state"))
        ship_to_raw = _cell(row, idx.get("ship_to_state"))
        ship_from_state = _resolve_state(ship_from_raw, seller_gstin)
        ship_to_state = _resolve_state(ship_to_raw, buyer_gstin)

        row_cgst = sign * comp_cgst_abs
        row_sgst = sign * comp_sgst_abs
        row_igst = sign * comp_igst_abs
        row_cess = sign * comp_cess_abs
        row_total_tax = sign * resolved_total_tax_abs
        row_tcs = sign * tcs_abs

        parsed_rows.append(
            AmazonMTRRow(
                row_number=row_number,
                report_segment=segment,
                seller_gstin=seller_gstin,
                invoice_number=_cell(row, idx.get("invoice_number")),
                invoice_date=invoice_date,
                transaction_type=row_txn_type,
                order_id=_cell(row, idx.get("order_id")),
                order_date=order_date,
                shipment_id=_cell(row, idx.get("shipment_id")),
                sku=_cell(row, idx.get("sku")),
                hsn_code=_cell(row, idx.get("hsn_code")),
                quantity=quantity_value,
                warehouse_id=_cell(row, idx.get("warehouse_id")),
                ship_from_state=ship_from_state,
                ship_to_state=ship_to_state,
                buyer_gstin=buyer_gstin,
                taxable_value=sign * taxable_abs,
                cgst=row_cgst,
                sgst=row_sgst,
                igst=row_igst,
                cess=row_cess,
                total_tax=row_total_tax,
                invoice_amount=sign * abs(invoice_amount_raw),
                tcs_amount=row_tcs,
                credit_note_no=_cell(row, idx.get("credit_note_no")),
                credit_note_date=credit_note_date,
            )
        )

        net_cgst += row_cgst
        net_sgst += row_sgst
        net_igst += row_igst
        net_cess += row_cess
        net_total_tax += row_total_tax
        tcs_reported_in_mtr += row_tcs

    if b2b_row_count and b2c_row_count:
        detected_segment = "MIXED"
    elif b2b_row_count:
        detected_segment = "B2B"
    elif b2c_row_count:
        detected_segment = "B2C"
    else:
        rt = (report_type or "auto").strip().lower()
        detected_segment = "B2B" if rt in {"b2b", "gst"} else "B2C"

    net_taxable_value = gross_taxable_value - returns_taxable_value
    return AmazonMTRParseResult(
        safe_end_state=_safe_end_state(exceptions),
        detected_segment=detected_segment,
        rows=tuple(parsed_rows),
        b2b_row_count=b2b_row_count,
        b2c_row_count=b2c_row_count,
        shipment_rows=shipment_rows,
        refund_rows=refund_rows,
        cancelled_rows_skipped=cancelled_rows_skipped,
        free_replacement_rows_skipped=free_replacement_rows_skipped,
        gross_taxable_value=gross_taxable_value,
        returns_taxable_value=returns_taxable_value,
        net_taxable_value=net_taxable_value,
        net_cgst=net_cgst,
        net_sgst=net_sgst,
        net_igst=net_igst,
        net_cess=net_cess,
        net_total_tax=net_total_tax,
        tcs_reported_in_mtr=tcs_reported_in_mtr,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
    )


# ---------------------------------------------------------------------------
# Amazon Settlement (V2 Flat File TSV/CSV + Date Range Unified Wide CSV)
# ---------------------------------------------------------------------------

_AMZ_SETTLEMENT_V2_ALIAS_GROUPS: dict[str, frozenset[str]] = {
    "settlement_id": _aliases("Settlement ID", "Settlement-Id", "Settlement Id"),
    "settlement_start_date": _aliases(
        "Settlement Start Date", "Settlement-Start-Date", "Settlement Start-Date"
    ),
    "settlement_end_date": _aliases(
        "Settlement End Date", "Settlement-End-Date", "Settlement End-Date"
    ),
    "deposit_date": _aliases("Deposit Date", "Deposit-Date"),
    "total_amount": _aliases("Total Amount", "Total-Amount"),
    "currency": _aliases("Currency"),
    "transaction_type": _aliases("Transaction Type", "Transaction-Type"),
    "order_id": _aliases("Order ID", "Order Id", "Order-Id"),
    "sku": _aliases("SKU", "Sku"),
    "posted_date": _aliases("Posted Date", "Posted-Date", "Posted Date Time"),
    "amount_type": _aliases("Amount Type", "Amount-Type"),
    "amount_description": _aliases("Amount Description", "Amount-Description"),
    "amount": _aliases("Amount"),
}

_AMZ_SETTLEMENT_WIDE_ALIAS_GROUPS: dict[str, frozenset[str]] = {
    "date": _aliases(
        "Date", "Date/Time", "Date Time", "Posted Date", "Transaction Date"
    ),
    "type": _aliases("Type", "Transaction Type"),
    "order_id": _aliases("Order ID", "Order Id"),
    "sku": _aliases("SKU", "Sku"),
    "product_sales": _aliases("Product Sales"),
    "product_sales_tax": _aliases("Product Sales Tax"),
    "selling_fees": _aliases("Selling Fees"),
    "fba_fees": _aliases("FBA Fees"),
    "other_transaction_fees": _aliases(
        "Other Transaction Fees", "Other Transaction Fee"
    ),
    "gst_on_fees": _aliases(
        "GST on Fees", "Tax on Fees", "GST on Selling Fees", "Taxes on Fees"
    ),
    "tcs": _aliases("TCS", "Marketplace Withheld Tax", "TCS Amount", "TCS Total"),
    "tds": _aliases("TDS", "194O", "194-O", "TDS 194O", "TDS 194-O", "TDS Amount"),
    "shipping_credits": _aliases("Shipping Credits"),
    "shipping_credits_tax": _aliases("Shipping Credits Tax"),
    "gift_wrap_credits": _aliases("Gift Wrap Credits"),
    "giftwrap_credits_tax": _aliases(
        "Giftwrap Credits Tax", "Gift Wrap Credits Tax"
    ),
    "promotional_rebates": _aliases("Promotional Rebates"),
    "promotional_rebates_tax": _aliases("Promotional Rebates Tax"),
    "other": _aliases("Other", "Other Adjustments"),
    "total": _aliases("Total", "Net Total", "Total Amount"),
    "settlement_id": _aliases("Settlement ID", "Settlement Id"),
    "currency": _aliases("Currency"),
}


def _amazon_settlement_header(keys: list[str]) -> dict[str, Any] | None:
    v2_map = _map_headers(keys, _AMZ_SETTLEMENT_V2_ALIAS_GROUPS)
    is_v2 = (
        (("amount_type" in v2_map or "amount_description" in v2_map) and "amount" in v2_map)
        or {"settlement_id", "transaction_type", "amount"}.issubset(v2_map.keys())
    )
    if is_v2:
        return {"format": "v2_flat_file", "map": v2_map}
    wide_map = _map_headers(keys, _AMZ_SETTLEMENT_WIDE_ALIAS_GROUPS)
    is_wide = "product_sales" in wide_map and (
        "selling_fees" in wide_map or "fba_fees" in wide_map or "total" in wide_map
    )
    if is_wide:
        return {"format": "date_range_wide", "map": wide_map}
    return None


def _settlement_text_tokens(raw: str) -> tuple[str, str]:
    text = re.sub(r"[\s_\-]+", " ", (raw or "").strip().lower()).strip()
    compact = text.replace(" ", "")
    return text, compact


def _classify_amazon_settlement(
    amount_type: str, amount_description: str, transaction_type: str
) -> str:
    at_text, at_compact = _settlement_text_tokens(amount_type)
    ad_text, ad_compact = _settlement_text_tokens(amount_description)
    combined_text = f"{at_text} {ad_text}".strip()
    combined_compact = f"{at_compact}{ad_compact}"

    # 1. TDS 194-O
    if (
        re.search(r"\b194 o\b", combined_text) is not None
        or "194o" in combined_compact
        or re.search(r"\btds\b", combined_text) is not None
    ):
        return "tds_194o"

    # 2. TCS (CGST / SGST incl. UTGST / IGST / other)
    is_tcs = (
        re.search(r"\btcs\b", combined_text) is not None
        or "marketplacewithheldtax" in combined_compact
        or "itemwithheldtax" in at_compact
    )
    if is_tcs:
        if re.search(r"\bcgst\b", combined_text) is not None:
            return "tcs_cgst"
        if (
            re.search(r"\bsgst\b", combined_text) is not None
            or re.search(r"\butgst\b", combined_text) is not None
        ):
            return "tcs_sgst"
        if re.search(r"\bigst\b", combined_text) is not None:
            return "tcs_igst"
        return "tcs_other"

    # 3. GST / tax on marketplace fees
    has_gst_token = re.search(r"\b(?:cgst|sgst|igst|utgst|gst)\b", combined_text) is not None
    has_fee_keyword = any(
        keyword in combined_compact
        for keyword in (
            "commission",
            "fee",
            "fba",
            "service",
            "shipping",
            "closing",
        )
    )
    has_tax_on = (
        re.search(r"\btax(?:es)?\s+on\b", combined_text) is not None
        or re.search(r"\bgst\s+on\b", combined_text) is not None
    )
    if (has_gst_token and has_fee_keyword) or (has_tax_on and has_fee_keyword):
        return "commission_gst"

    # 4. Marketplace commission / FBA / shipping / closing / storage fees
    fee_amount_types = {
        "itemfees",
        "fbafees",
        "servicefee",
        "servicefees",
        "othertransactionfees",
        "othertransactionfee",
        "shippingfees",
    }
    if at_compact in fee_amount_types:
        return "commission_fee"
    if any(
        keyword in ad_compact
        for keyword in (
            "commission",
            "fixedclosingfee",
            "fbaperunit",
            "shippinghb",
            "weighthandling",
            "storagefee",
            "closingfee",
            "fulfillmentfee",
        )
    ):
        return "commission_fee"
    if (
        ("fba" in ad_compact and "fee" in ad_compact)
        or ("service" in ad_compact and "fee" in ad_compact)
        or "transactionfee" in ad_compact
    ):
        return "commission_fee"

    # 5. Product principal and product tax (ItemPrice)
    if "itemprice" in at_compact:
        if "tax" in ad_compact or ad_compact in {
            "cgst",
            "sgst",
            "igst",
            "utgst",
            "shippingtax",
            "giftwraptax",
        }:
            return "tax"
        if "principal" in ad_compact or ad_compact in {"", "price", "itemprice"}:
            return "principal"
        return "other"

    return "other"


def _parse_amazon_settlement_v2(
    rows: list[list[str]], header_idx: int, idx: dict[str, int]
) -> AmazonSettlementParseResult:
    source = "amazon_settlement_parser"
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    header_settlement_id = ""
    settlement_start_date: date | None = None
    settlement_end_date: date | None = None
    deposit_date: date | None = None
    header_total_amount: Decimal | None = None
    currency_seen = ""
    currency_flagged = False

    def _check_currency(raw_currency: str, row_number: int) -> None:
        nonlocal currency_seen, currency_flagged
        cur = raw_currency.strip().upper()
        if not cur:
            return
        if not currency_seen:
            currency_seen = cur
        elif currency_seen == cur:
            pass
        if cur != "INR" and not currency_flagged:
            currency_flagged = True
            exceptions.append(
                _hard_exception(
                    source,
                    "UNSUPPORTED_MARKETPLACE_CURRENCY",
                    f"Currency '{cur}' is not supported; only INR marketplace settlements are allowed.",
                    metadata={"currency": cur, "row_number": row_number},
                )
            )

    parsed_rows: list[AmazonSettlementRow] = []
    gross_product_sales = ZERO
    refund_product_sales = ZERO
    net_gst_collected = ZERO
    commission_and_selling_fees = ZERO
    commission_gst = ZERO
    tcs_cgst = ZERO
    tcs_sgst = ZERO
    tcs_igst = ZERO
    tcs_deducted = ZERO
    tds_194o_deducted = ZERO
    other_adjustments = ZERO
    net_payout_amount = ZERO

    for row_number, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        if _is_summary_or_separator_row(row):
            continue

        txn_type_raw = _cell(row, idx.get("transaction_type"))
        total_amount_raw = _cell(row, idx.get("total_amount"))
        settlement_id_cell = _cell(row, idx.get("settlement_id"))
        currency_cell = _cell(row, idx.get("currency"))
        _check_currency(currency_cell, row_number)

        # Header summary row: blank transaction type with populated total-amount
        if not txn_type_raw and total_amount_raw and not _cell(row, idx.get("amount")):
            if settlement_id_cell:
                header_settlement_id = settlement_id_cell
            for field_name, setter in (
                ("settlement_start_date", "start"),
                ("settlement_end_date", "end"),
                ("deposit_date", "deposit"),
            ):
                raw_dt = _cell(row, idx.get(field_name))
                if not raw_dt:
                    continue
                try:
                    parsed_dt = parse_marketplace_ist_date(raw_dt)
                except ValueError as exc:
                    exceptions.append(
                        _hard_exception(
                            source,
                            "INVALID_MARKETPLACE_ROW_DATE",
                            f"Row {row_number} {field_name} is malformed: {exc}",
                            metadata={"row_number": row_number, field_name: raw_dt},
                        )
                    )
                    continue
                if setter == "start":
                    settlement_start_date = parsed_dt
                elif setter == "end":
                    settlement_end_date = parsed_dt
                else:
                    deposit_date = parsed_dt
            try:
                header_total_amount = _parse_money(total_amount_raw)
            except ValueError as exc:
                exceptions.append(
                    _hard_exception(
                        source,
                        "INVALID_MARKETPLACE_ROW_AMOUNT",
                        _bad_amount_text(exc, rows[header_idx], row, idx, row_number, "header total-amount is malformed"),
                        metadata={"row_number": row_number},
                    )
                )
            continue

        amount_raw = _cell(row, idx.get("amount"))
        if not txn_type_raw and not amount_raw:
            continue

        posted_date_raw = _cell(row, idx.get("posted_date"))
        try:
            posted_date = parse_marketplace_optional_ist_date(posted_date_raw)
        except ValueError as exc:
            exceptions.append(
                _hard_exception(
                    source,
                    "INVALID_MARKETPLACE_ROW_DATE",
                    f"Row {row_number} posted date is malformed: {exc}",
                    metadata={"row_number": row_number, "posted_date": posted_date_raw},
                )
            )
            continue
        try:
            amount = _parse_money(amount_raw)
        except ValueError as exc:
            exceptions.append(
                _hard_exception(
                    source,
                    "INVALID_MARKETPLACE_ROW_AMOUNT",
                    _bad_amount_text(exc, rows[header_idx], row, idx, row_number, "amount is malformed"),
                    metadata={"row_number": row_number, "amount": amount_raw},
                )
            )
            continue

        amount_type_raw = _cell(row, idx.get("amount_type"))
        amount_description_raw = _cell(row, idx.get("amount_description"))
        category = _classify_amazon_settlement(
            amount_type_raw, amount_description_raw, txn_type_raw
        )
        txn_lower = re.sub(r"[\s_\-]+", " ", txn_type_raw.strip().lower())
        is_refund_txn = "refund" in txn_lower or "return" in txn_lower

        if category == "tcs_cgst":
            tcs_cgst -= amount
            tcs_deducted -= amount
        elif category == "tcs_sgst":
            tcs_sgst -= amount
            tcs_deducted -= amount
        elif category == "tcs_igst":
            tcs_igst -= amount
            tcs_deducted -= amount
        elif category == "tcs_other":
            tcs_deducted -= amount
        elif category == "tds_194o":
            tds_194o_deducted -= amount
        elif category == "commission_gst":
            commission_gst -= amount
        elif category == "commission_fee":
            commission_and_selling_fees -= amount
        elif category == "principal":
            if is_refund_txn:
                refund_product_sales += abs(amount)
            else:
                gross_product_sales += amount
        elif category == "tax":
            net_gst_collected += amount
        else:
            other_adjustments += amount

        net_payout_amount += amount
        parsed_rows.append(
            AmazonSettlementRow(
                row_number=row_number,
                settlement_id=settlement_id_cell or header_settlement_id,
                transaction_type=txn_type_raw,
                order_id=_cell(row, idx.get("order_id")),
                sku=_cell(row, idx.get("sku")),
                posted_date=posted_date,
                amount_type=amount_type_raw,
                amount_description=amount_description_raw,
                amount=amount,
                category=category,
            )
        )

    net_product_sales = gross_product_sales - refund_product_sales
    if (
        header_total_amount is not None
        and abs(header_total_amount - net_payout_amount) > MONEY_TOLERANCE
    ):
        diff = abs(header_total_amount - net_payout_amount)
        msg = (
            f"Header settlement total Rs {header_total_amount} differs from parsed detail "
            f"payout Rs {net_payout_amount} by Rs {diff}."
        )
        exceptions.append(
            _review_exception(
                source,
                "AMAZON_SETTLEMENT_TOTAL_MISMATCH",
                msg,
                amount_diff=diff,
                metadata={"header_total_amount": str(header_total_amount)},
            )
        )
        warnings.append(f"AMAZON_SETTLEMENT_TOTAL_MISMATCH: {msg}")

    settlement_id = header_settlement_id or next(
        (r.settlement_id for r in parsed_rows if r.settlement_id), ""
    )
    return AmazonSettlementParseResult(
        safe_end_state=_safe_end_state(exceptions),
        format_detected="v2_flat_file",
        settlement_id=settlement_id,
        deposit_date=deposit_date,
        settlement_start_date=settlement_start_date,
        settlement_end_date=settlement_end_date,
        currency=currency_seen.upper() if currency_seen else "INR",
        rows=tuple(parsed_rows),
        gross_product_sales=gross_product_sales,
        refund_product_sales=refund_product_sales,
        net_product_sales=net_product_sales,
        net_gst_collected=net_gst_collected,
        commission_and_selling_fees=commission_and_selling_fees,
        commission_gst=commission_gst,
        tcs_cgst=tcs_cgst,
        tcs_sgst=tcs_sgst,
        tcs_igst=tcs_igst,
        tcs_deducted=tcs_deducted,
        tds_194o_deducted=tds_194o_deducted,
        other_adjustments=other_adjustments,
        header_total_amount=header_total_amount,
        net_payout_amount=net_payout_amount,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
    )


def _parse_amazon_settlement_wide(
    rows: list[list[str]], header_idx: int, idx: dict[str, int]
) -> AmazonSettlementParseResult:
    source = "amazon_settlement_parser"
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    currency_seen = ""
    currency_flagged = False
    settlement_id = ""
    parsed_rows: list[AmazonSettlementRow] = []

    gross_product_sales = ZERO
    refund_product_sales = ZERO
    net_gst_collected = ZERO
    commission_and_selling_fees = ZERO
    commission_gst = ZERO
    tcs_deducted = ZERO
    tds_194o_deducted = ZERO
    other_adjustments = ZERO
    net_payout_amount = ZERO

    for row_number, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        if _is_summary_or_separator_row(row):
            continue

        type_raw = _cell(row, idx.get("type"))
        type_lower = re.sub(r"[\s_\-]+", " ", type_raw.strip().lower())
        if type_lower in {"summary", "total"}:
            continue
        order_id = _cell(row, idx.get("order_id"))
        sku = _cell(row, idx.get("sku"))
        if not type_lower and not order_id and not any(
            _cell(row, idx.get(k)) for k in ("product_sales", "total", "selling_fees", "fba_fees")
        ):
            continue

        date_raw = _cell(row, idx.get("date"))
        try:
            posted_date = parse_marketplace_ist_date(date_raw)
        except ValueError as exc:
            exceptions.append(
                _hard_exception(
                    source,
                    "INVALID_MARKETPLACE_ROW_DATE",
                    f"Row {row_number} date is malformed: {exc}",
                    metadata={"row_number": row_number, "date": date_raw},
                )
            )
            continue

        numeric_fields = (
            "product_sales",
            "product_sales_tax",
            "selling_fees",
            "fba_fees",
            "other_transaction_fees",
            "gst_on_fees",
            "tcs",
            "tds",
            "shipping_credits",
            "shipping_credits_tax",
            "gift_wrap_credits",
            "giftwrap_credits_tax",
            "promotional_rebates",
            "promotional_rebates_tax",
            "other",
            "total",
        )
        values: dict[str, Decimal] = {}
        total_raw_text = _cell(row, idx.get("total"))
        try:
            for field_name in numeric_fields:
                values[field_name] = _parse_money(_cell(row, idx.get(field_name)))
        except ValueError as exc:
            exceptions.append(
                _hard_exception(
                    source,
                    "INVALID_MARKETPLACE_ROW_AMOUNT",
                    _bad_amount_text(exc, rows[header_idx], row, idx, row_number, "has malformed amount"),
                    metadata={"row_number": row_number},
                )
            )
            continue

        cur_cell = _cell(row, idx.get("currency")).strip().upper()
        if cur_cell:
            if not currency_seen:
                currency_seen = cur_cell
            if cur_cell != "INR" and not currency_flagged:
                currency_flagged = True
                exceptions.append(
                    _hard_exception(
                        source,
                        "UNSUPPORTED_MARKETPLACE_CURRENCY",
                        f"Currency '{cur_cell}' is not supported; only INR marketplace settlements are allowed.",
                        metadata={"currency": cur_cell, "row_number": row_number},
                    )
                )
        row_settlement_id = _cell(row, idx.get("settlement_id"))
        if row_settlement_id and not settlement_id:
            settlement_id = row_settlement_id

        is_refund_txn = "refund" in type_lower or "return" in type_lower
        component_pairs: list[tuple[str, str, str, Decimal, str]] = [
            ("product_sales", "ProductSales", "Product Sales", values["product_sales"], "principal"),
            ("product_sales_tax", "ProductSalesTax", "Product Sales Tax", values["product_sales_tax"], "tax"),
            ("selling_fees", "SellingFees", "Selling Fees", values["selling_fees"], "commission_fee"),
            ("fba_fees", "FBAFees", "FBA Fees", values["fba_fees"], "commission_fee"),
            (
                "other_transaction_fees",
                "OtherTransactionFees",
                "Other Transaction Fees",
                values["other_transaction_fees"],
                "commission_fee",
            ),
            ("gst_on_fees", "GSTOnFees", "GST on Fees", values["gst_on_fees"], "commission_gst"),
            ("tcs", "TCS", "Marketplace Withheld Tax", values["tcs"], "tcs_other"),
            ("tds", "TDS194O", "TDS 194-O", values["tds"], "tds_194o"),
            (
                "shipping_credits",
                "ShippingCredits",
                "Shipping Credits",
                values["shipping_credits"],
                "other",
            ),
            (
                "shipping_credits_tax",
                "ShippingCreditsTax",
                "Shipping Credits Tax",
                values["shipping_credits_tax"],
                "tax",
            ),
            (
                "gift_wrap_credits",
                "GiftWrapCredits",
                "Gift Wrap Credits",
                values["gift_wrap_credits"],
                "other",
            ),
            (
                "giftwrap_credits_tax",
                "GiftwrapCreditsTax",
                "Giftwrap Credits Tax",
                values["giftwrap_credits_tax"],
                "tax",
            ),
            (
                "promotional_rebates",
                "PromotionalRebates",
                "Promotional Rebates",
                values["promotional_rebates"],
                "other",
            ),
            (
                "promotional_rebates_tax",
                "PromotionalRebatesTax",
                "Promotional Rebates Tax",
                values["promotional_rebates_tax"],
                "tax",
            ),
            ("other", "OtherAdjustments", "Other", values["other"], "other"),
        ]

        component_sum = ZERO
        for field_name, amount_type, description, amount, category in component_pairs:
            if _cell(row, idx.get(field_name)) == "" and amount == ZERO:
                continue
            component_sum += amount
            if category == "principal":
                if is_refund_txn:
                    refund_product_sales += abs(amount)
                else:
                    gross_product_sales += amount
            elif category == "tax":
                net_gst_collected += amount
            elif category == "commission_fee":
                commission_and_selling_fees -= amount
            elif category == "commission_gst":
                commission_gst -= amount
            elif category == "tcs_other":
                tcs_deducted -= amount
            elif category == "tds_194o":
                tds_194o_deducted -= amount
            elif category == "other":
                other_adjustments += amount
            if amount == ZERO and _cell(row, idx.get(field_name)) == "":
                continue
            parsed_rows.append(
                AmazonSettlementRow(
                    row_number=row_number,
                    settlement_id=row_settlement_id or settlement_id,
                    transaction_type=type_raw,
                    order_id=order_id,
                    sku=sku,
                    posted_date=posted_date,
                    amount_type=amount_type,
                    amount_description=description,
                    amount=amount,
                    category=category,
                )
            )

        net_payout_amount += component_sum
        if total_raw_text:
            total_value = values["total"]
            if abs(total_value - component_sum) > MONEY_TOLERANCE:
                diff = abs(total_value - component_sum)
                msg = (
                    f"Row {row_number} Total Rs {total_value} differs from component sum "
                    f"Rs {component_sum} by Rs {diff}."
                )
                exceptions.append(
                    _review_exception(
                        source,
                        "AMAZON_SETTLEMENT_TOTAL_MISMATCH",
                        msg,
                        amount_diff=diff,
                        metadata={"row_number": row_number},
                    )
                )
                warnings.append(f"AMAZON_SETTLEMENT_TOTAL_MISMATCH: {msg}")

    net_product_sales = gross_product_sales - refund_product_sales
    return AmazonSettlementParseResult(
        safe_end_state=_safe_end_state(exceptions),
        format_detected="date_range_wide",
        settlement_id=settlement_id,
        deposit_date=None,
        settlement_start_date=None,
        settlement_end_date=None,
        currency=currency_seen.upper() if currency_seen else "INR",
        rows=tuple(parsed_rows),
        gross_product_sales=gross_product_sales,
        refund_product_sales=refund_product_sales,
        net_product_sales=net_product_sales,
        net_gst_collected=net_gst_collected,
        commission_and_selling_fees=commission_and_selling_fees,
        commission_gst=commission_gst,
        tcs_cgst=ZERO,
        tcs_sgst=ZERO,
        tcs_igst=ZERO,
        tcs_deducted=tcs_deducted,
        tds_194o_deducted=tds_194o_deducted,
        other_adjustments=other_adjustments,
        header_total_amount=None,
        net_payout_amount=net_payout_amount,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
    )


def parse_amazon_settlement_csv(csv_text: str) -> AmazonSettlementParseResult:
    """Parse Amazon settlement V2 Flat File (TSV/CSV) or Date Range unified wide CSV."""
    text = _prepare_csv_text(csv_text)
    _, header_idx, rows, _, info = _locate_header(text, _amazon_settlement_header)
    if not isinstance(info, dict):
        raise TypeError("Amazon settlement header metadata must be a dict.")
    fmt = info.get("format")
    mapping = info.get("map")
    if not isinstance(mapping, dict):
        raise TypeError("Amazon settlement header mapping must be a dict.")
    if fmt == "date_range_wide":
        return _parse_amazon_settlement_wide(rows, header_idx, mapping)
    return _parse_amazon_settlement_v2(rows, header_idx, mapping)


# ---------------------------------------------------------------------------
# Flipkart Sales / GSTR-1 Tax Report CSV parser
# ---------------------------------------------------------------------------

_FK_SALES_ALIAS_GROUPS: dict[str, frozenset[str]] = {
    "seller_gstin": _aliases("Seller GSTIN", "GSTIN of Seller"),
    "order_id": _aliases("Order ID", "Order Id"),
    "order_item_id": _aliases("Order Item ID", "Order Item Id"),
    "invoice_number": _aliases(
        "Buyer Invoice ID", "Invoice ID", "Invoice Number", "Buyer Invoice No"
    ),
    "invoice_date": _aliases("Buyer Invoice Date", "Invoice Date"),
    "credit_note_date": _aliases("Credit Note Date"),
    "order_date": _aliases("Order Date"),
    "event_type": _aliases("Event Type"),
    "event_sub_type": _aliases("Event Sub Type", "Event Subtype"),
    "sku": _aliases("SKU", "SKU ID", "Seller SKU"),
    "fsn": _aliases("FSN"),
    "hsn_code": _aliases("HSN Code", "HSN", "HSN/SAC"),
    "quantity": _aliases("Item Quantity", "Quantity", "Qty"),
    "ship_from_state": _aliases(
        "Order Shipped From State",
        "Ship From State",
        "Warehouse State",
        "Seller State",
        "Shipped From State",
    ),
    "delivery_state": _aliases(
        "Customer's Delivery State",
        "Customer Delivery State",
        "Delivery State",
        "Customer's Billing State",
        "Buyer State",
        "Place of Supply",
    ),
    "buyer_gstin": _aliases("Customer's GSTIN", "Customer GSTIN", "Buyer GSTIN"),
    "final_invoice_amount": _aliases(
        "Final Invoice Amount", "Buyer Invoice Amount", "Invoice Amount"
    ),
    "taxable_value": _aliases("Taxable Value"),
    "igst": _aliases("IGST Amount", "IGST"),
    "cgst": _aliases("CGST Amount", "CGST"),
    "sgst": _aliases("SGST Amount", "SGST"),
    "cess": _aliases("Luxury Cess Amount", "Cess Amount", "Cess"),
    "tcs_igst": _aliases("TCS IGST Amount", "TCS IGST"),
    "tcs_cgst": _aliases("TCS CGST Amount", "TCS CGST"),
    "tcs_sgst": _aliases("TCS SGST Amount", "TCS SGST"),
    "tds_194o_amount": _aliases(
        "TDS 194O Amount", "TDS 194-O Amount", "TDS Amount", "TDS 194O"
    ),
    "marketplace_fee": _aliases("Marketplace Fee", "Total Marketplace Fee"),
    "commission": _aliases("Commission"),
    "fixed_fee": _aliases("Fixed Fee"),
    "collection_fee": _aliases("Collection Fee"),
    "shipping_fee": _aliases("Shipping Fee"),
    "reverse_shipping_fee": _aliases("Reverse Shipping Fee"),
    "marketplace_fee_gst": _aliases(
        "Taxes on Marketplace Fee", "GST on Marketplace Fee", "Tax on Marketplace Fee"
    ),
    "bank_settlement_value": _aliases("Bank Settlement Value", "Settlement Value"),
}


def _flipkart_sales_header(keys: list[str]) -> dict[str, int] | None:
    mapping = _map_headers(keys, _FK_SALES_ALIAS_GROUPS)
    if "invoice_date" not in mapping or "taxable_value" not in mapping:
        return None
    if not any(k in mapping for k in ("order_id", "sku", "event_type", "invoice_number")):
        return None
    return mapping


def parse_flipkart_sales_csv(csv_text: str) -> FlipkartSalesParseResult:
    """Parse Flipkart Seller Hub Sales / GSTR-1 Tax Report CSV with strict IST/Decimal rules."""
    source = "flipkart_sales_parser"
    text = _prepare_csv_text(csv_text)
    _, header_idx, rows, _, raw_mapping = _locate_header(text, _flipkart_sales_header)
    if not isinstance(raw_mapping, dict):
        raise TypeError("Flipkart sales header mapping must be a dict.")
    idx: dict[str, int] = raw_mapping

    settlement_column_fields = (
        "marketplace_fee",
        "commission",
        "fixed_fee",
        "collection_fee",
        "shipping_fee",
        "reverse_shipping_fee",
        "marketplace_fee_gst",
        "bank_settlement_value",
    )
    has_settlement_columns = any(k in idx for k in settlement_column_fields)

    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []
    parsed_rows: list[FlipkartSalesRow] = []

    sale_rows = 0
    return_rows = 0
    cancelled_rows_skipped = 0
    b2b_row_count = 0
    b2c_row_count = 0
    gross_taxable_value = ZERO
    returns_taxable_value = ZERO
    net_cgst = ZERO
    net_sgst = ZERO
    net_igst = ZERO
    net_cess = ZERO
    net_total_tax = ZERO
    tcs_cgst = ZERO
    tcs_sgst = ZERO
    tcs_igst = ZERO
    tcs_total = ZERO
    tds_194o_total = ZERO
    marketplace_fee_total = ZERO
    marketplace_fee_gst_total = ZERO
    bank_settlement_total = ZERO

    # Detect file-level fee sign convention across positive sale rows so fee charges stay
    # positive expenses (including Reverse Shipping Fee on Return/RTO rows) while fee
    # waivers/reversals reduce net fees.
    sale_fee_values: list[Decimal] = []
    fallback_fee_values: list[Decimal] = []
    for _, probe_row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        if _is_summary_or_separator_row(probe_row):
            continue
        try:
            probe_taxable = _parse_money(_cell(probe_row, idx.get("taxable_value")))
            probe_mf_cell = _cell(probe_row, idx.get("marketplace_fee"))
            if probe_mf_cell:
                probe_fee = _parse_money(probe_mf_cell)
            else:
                probe_fee = (
                    _parse_money(_cell(probe_row, idx.get("commission")))
                    + _parse_money(_cell(probe_row, idx.get("fixed_fee")))
                    + _parse_money(_cell(probe_row, idx.get("collection_fee")))
                    + _parse_money(_cell(probe_row, idx.get("shipping_fee")))
                    + _parse_money(_cell(probe_row, idx.get("reverse_shipping_fee")))
                )
        except ValueError:
            continue
        if probe_fee == ZERO:
            continue
        fallback_fee_values.append(probe_fee)
        probe_ev = re.sub(
            r"[\s_\-]+", " ", _cell(probe_row, idx.get("event_type")).strip().lower()
        ).strip()
        probe_sub = re.sub(
            r"[\s_\-]+", " ", _cell(probe_row, idx.get("event_sub_type")).strip().lower()
        ).strip()
        probe_combined = f"{probe_ev} {probe_sub}".strip()
        if probe_ev == "sale" or ("return" in probe_combined and "cancel" in probe_combined):
            probe_is_sale = True
        elif "cancel" in probe_combined:
            probe_is_sale = False
        elif (
            "return" in probe_combined
            or re.search(r"\brto\b", probe_combined) is not None
            or "customer return" in probe_combined
            or "courier return" in probe_combined
        ):
            probe_is_sale = False
        elif probe_ev in {"", "order"} or "sale" in probe_combined:
            probe_is_sale = True
        else:
            probe_is_sale = False
        if probe_is_sale and probe_taxable > ZERO:
            sale_fee_values.append(probe_fee)
    fee_sign_values = sale_fee_values or fallback_fee_values
    fee_sign = (
        Decimal("-1")
        if fee_sign_values and sum(fee_sign_values, ZERO) < ZERO
        else Decimal("1")
    )

    for row_number, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        if _is_summary_or_separator_row(row):
            continue

        invoice_date_raw = _cell(row, idx.get("invoice_date"))
        order_date_raw = _cell(row, idx.get("order_date"))
        credit_note_date_raw = _cell(row, idx.get("credit_note_date"))
        try:
            invoice_date = parse_marketplace_ist_date(invoice_date_raw)
            order_date = parse_marketplace_optional_ist_date(order_date_raw)
            credit_note_date = parse_marketplace_optional_ist_date(credit_note_date_raw)
        except ValueError as exc:
            exceptions.append(
                _hard_exception(
                    source,
                    "INVALID_MARKETPLACE_ROW_DATE",
                    f"Row {row_number} has malformed date: {exc}",
                    metadata={
                        "row_number": row_number,
                        "invoice_date": invoice_date_raw,
                        "order_date": order_date_raw,
                        "credit_note_date": credit_note_date_raw,
                    },
                )
            )
            continue

        try:
            taxable_raw = _parse_money(_cell(row, idx.get("taxable_value")))
            cgst_raw = _parse_money(_cell(row, idx.get("cgst")))
            sgst_raw = _parse_money(_cell(row, idx.get("sgst")))
            igst_raw = _parse_money(_cell(row, idx.get("igst")))
            cess_raw = _parse_money(_cell(row, idx.get("cess")))
            final_invoice_raw = _parse_money(_cell(row, idx.get("final_invoice_amount")))
            quantity_value = _parse_quantity(_cell(row, idx.get("quantity")))
            tcs_cgst_raw = _parse_money(_cell(row, idx.get("tcs_cgst")))
            tcs_sgst_raw = _parse_money(_cell(row, idx.get("tcs_sgst")))
            tcs_igst_raw = _parse_money(_cell(row, idx.get("tcs_igst")))
            tds_raw = _parse_money(_cell(row, idx.get("tds_194o_amount")))
            mf_cell = _cell(row, idx.get("marketplace_fee"))
            if mf_cell:
                raw_marketplace_fee = _parse_money(mf_cell)
            else:
                raw_marketplace_fee = (
                    _parse_money(_cell(row, idx.get("commission")))
                    + _parse_money(_cell(row, idx.get("fixed_fee")))
                    + _parse_money(_cell(row, idx.get("collection_fee")))
                    + _parse_money(_cell(row, idx.get("shipping_fee")))
                    + _parse_money(_cell(row, idx.get("reverse_shipping_fee")))
                )
            raw_marketplace_fee_gst = _parse_money(
                _cell(row, idx.get("marketplace_fee_gst"))
            )
            bank_settlement_raw_text = _cell(row, idx.get("bank_settlement_value"))
            raw_bank_settlement = (
                _parse_money(bank_settlement_raw_text)
                if bank_settlement_raw_text
                else None
            )
        except ValueError as exc:
            exceptions.append(
                _hard_exception(
                    source,
                    "INVALID_MARKETPLACE_ROW_AMOUNT",
                    _bad_amount_text(exc, rows[header_idx], row, idx, row_number, "has malformed amount/quantity"),
                    metadata={"row_number": row_number},
                )
            )
            continue

        event_type_raw = _cell(row, idx.get("event_type"))
        event_sub_raw = _cell(row, idx.get("event_sub_type"))
        ev_text = re.sub(r"[\s_\-]+", " ", event_type_raw.strip().lower()).strip()
        sub_text = re.sub(r"[\s_\-]+", " ", event_sub_raw.strip().lower()).strip()
        combined_event = f"{ev_text} {sub_text}".strip()

        taxable_abs = abs(taxable_raw)
        comp_cgst_abs = abs(cgst_raw)
        comp_sgst_abs = abs(sgst_raw)
        comp_igst_abs = abs(igst_raw)
        comp_cess_abs = abs(cess_raw)
        comp_tax_abs = comp_cgst_abs + comp_sgst_abs + comp_igst_abs + comp_cess_abs
        if (comp_cgst_abs > ZERO or comp_sgst_abs > ZERO) and comp_igst_abs > ZERO:
            msg = (
                f"Row {row_number}: both intra-state CGST/SGST and inter-state IGST are "
                "present on the same invoice line, which is illegal under Indian GST."
            )
            exceptions.append(
                _review_exception(
                    source,
                    "CONFLICTING_GST_TAX_HEADS",
                    msg,
                    amount_diff=ZERO,
                    metadata={"row_number": row_number},
                )
            )
            warnings.append(f"CONFLICTING_GST_TAX_HEADS: {msg}")

        if ev_text == "sale" or ("return" in combined_event and "cancel" in combined_event):
            treatment = "sale"
        elif "cancel" in combined_event:
            treatment = "cancellation"
        elif (
            "return" in combined_event
            or re.search(r"\brto\b", combined_event) is not None
            or "customer return" in combined_event
            or "courier return" in combined_event
        ):
            treatment = "return"
        elif ev_text in {"", "order"} or "sale" in combined_event:
            treatment = "sale"
        else:
            msg = (
                f"Row {row_number}: unrecognized Flipkart event type '{event_type_raw}' / "
                f"sub type '{event_sub_raw}'. Treated provisionally as a sale requiring review."
            )
            exceptions.append(
                _review_exception(
                    source,
                    "UNKNOWN_FLIPKART_EVENT_TYPE",
                    msg,
                    amount_diff=taxable_abs,
                    metadata={
                        "row_number": row_number,
                        "event_type": event_type_raw,
                        "event_sub_type": event_sub_raw,
                    },
                )
            )
            warnings.append(f"UNKNOWN_FLIPKART_EVENT_TYPE: {msg}")
            treatment = "sale"

        if treatment == "cancellation":
            if taxable_abs == ZERO and comp_tax_abs == ZERO:
                cancelled_rows_skipped += 1
                continue
            sign = Decimal("-1")
            return_rows += 1
            returns_taxable_value += taxable_abs
        elif treatment == "return":
            sign = Decimal("-1")
            return_rows += 1
            returns_taxable_value += taxable_abs
        else:
            sign = Decimal("1")
            sale_rows += 1
            gross_taxable_value += taxable_abs

        buyer_gstin = _cell(row, idx.get("buyer_gstin")).strip().upper()
        if buyer_gstin and not validate_gstin(buyer_gstin).valid:
            msg = (
                f"Row {row_number}: the buyer's GST number {buyer_gstin} is not right. Ask the "
                "buyer for the correct one."
            )
            exceptions.append(
                _review_exception(
                    source,
                    "INVALID_MARKETPLACE_BUYER_GSTIN",
                    msg,
                    amount_diff=ZERO,
                    metadata={"row_number": row_number, "buyer_gstin": buyer_gstin},
                )
            )
            warnings.append(f"INVALID_MARKETPLACE_BUYER_GSTIN: {msg}")
        if buyer_gstin:
            b2b_row_count += 1
        else:
            b2c_row_count += 1

        seller_gstin = _cell(row, idx.get("seller_gstin")).strip().upper()
        ship_from_raw = _cell(row, idx.get("ship_from_state"))
        delivery_raw = _cell(row, idx.get("delivery_state"))
        ship_from_state = _resolve_state(ship_from_raw, seller_gstin)
        delivery_state = _resolve_state(delivery_raw, buyer_gstin)

        row_cgst = sign * comp_cgst_abs
        row_sgst = sign * comp_sgst_abs
        row_igst = sign * comp_igst_abs
        row_cess = sign * comp_cess_abs
        row_total_tax = sign * comp_tax_abs
        row_tcs_cgst = sign * abs(tcs_cgst_raw)
        row_tcs_sgst = sign * abs(tcs_sgst_raw)
        row_tcs_igst = sign * abs(tcs_igst_raw)
        row_tcs_total = row_tcs_cgst + row_tcs_sgst + row_tcs_igst
        row_tds = sign * abs(tds_raw)
        row_marketplace_fee = fee_sign * raw_marketplace_fee
        row_marketplace_fee_gst = fee_sign * raw_marketplace_fee_gst
        row_bank_settlement = raw_bank_settlement

        parsed_rows.append(
            FlipkartSalesRow(
                row_number=row_number,
                seller_gstin=seller_gstin,
                order_id=_cell(row, idx.get("order_id")),
                order_item_id=_cell(row, idx.get("order_item_id")),
                invoice_number=_cell(row, idx.get("invoice_number")),
                invoice_date=invoice_date,
                order_date=order_date,
                event_type=ev_text or "sale",
                event_sub_type=sub_text,
                sku=_cell(row, idx.get("sku")),
                fsn=_cell(row, idx.get("fsn")),
                hsn_code=_cell(row, idx.get("hsn_code")),
                quantity=quantity_value,
                ship_from_state=ship_from_state,
                delivery_state=delivery_state,
                buyer_gstin=buyer_gstin,
                taxable_value=sign * taxable_abs,
                cgst=row_cgst,
                sgst=row_sgst,
                igst=row_igst,
                cess=row_cess,
                total_tax=row_total_tax,
                final_invoice_amount=sign * abs(final_invoice_raw),
                tcs_cgst=row_tcs_cgst,
                tcs_sgst=row_tcs_sgst,
                tcs_igst=row_tcs_igst,
                tcs_total=row_tcs_total,
                tds_194o_amount=row_tds,
                marketplace_fee=row_marketplace_fee,
                marketplace_fee_gst=row_marketplace_fee_gst,
                bank_settlement_value=row_bank_settlement,
                credit_note_date=credit_note_date,
            )
        )

        net_cgst += row_cgst
        net_sgst += row_sgst
        net_igst += row_igst
        net_cess += row_cess
        net_total_tax += row_total_tax
        tcs_cgst += row_tcs_cgst
        tcs_sgst += row_tcs_sgst
        tcs_igst += row_tcs_igst
        tcs_total += row_tcs_total
        tds_194o_total += row_tds
        marketplace_fee_total += row_marketplace_fee
        marketplace_fee_gst_total += row_marketplace_fee_gst
        if row_bank_settlement is not None:
            bank_settlement_total += row_bank_settlement

    net_taxable_value = gross_taxable_value - returns_taxable_value
    return FlipkartSalesParseResult(
        safe_end_state=_safe_end_state(exceptions),
        rows=tuple(parsed_rows),
        sale_rows=sale_rows,
        return_rows=return_rows,
        cancelled_rows_skipped=cancelled_rows_skipped,
        b2b_row_count=b2b_row_count,
        b2c_row_count=b2c_row_count,
        gross_taxable_value=gross_taxable_value,
        returns_taxable_value=returns_taxable_value,
        net_taxable_value=net_taxable_value,
        net_cgst=net_cgst,
        net_sgst=net_sgst,
        net_igst=net_igst,
        net_cess=net_cess,
        net_total_tax=net_total_tax,
        tcs_cgst=tcs_cgst,
        tcs_sgst=tcs_sgst,
        tcs_igst=tcs_igst,
        tcs_total=tcs_total,
        tds_194o_total=tds_194o_total,
        marketplace_fee_total=marketplace_fee_total,
        marketplace_fee_gst_total=marketplace_fee_gst_total,
        bank_settlement_total=bank_settlement_total,
        has_settlement_columns=has_settlement_columns,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
    )


# ---------------------------------------------------------------------------
# Flipkart Payment / Settlement Report CSV parser
# ---------------------------------------------------------------------------

_FK_SETTLEMENT_ALIAS_GROUPS: dict[str, frozenset[str]] = {
    "neft_id": _aliases("NEFT ID", "Neft ID"),
    "payment_date": _aliases("Payment Date"),
    "order_id": _aliases("Order ID", "Order Id"),
    "order_item_id": _aliases("Order Item ID", "Order Item Id"),
    "order_item_value": _aliases("Order Item Value"),
    "marketplace_fee": _aliases("Marketplace Fee", "Total Marketplace Fee"),
    "commission": _aliases("Commission"),
    "fixed_fee": _aliases("Fixed Fee"),
    "collection_fee": _aliases("Collection Fee"),
    "shipping_fee": _aliases("Shipping Fee"),
    "reverse_shipping_fee": _aliases("Reverse Shipping Fee"),
    "marketplace_fee_gst": _aliases(
        "Taxes",
        "GST on Marketplace Fee",
        "Taxes on Marketplace Fee",
        "Tax on Marketplace Fee",
    ),
    "tcs": _aliases("TCS", "Total TCS"),
    "tcs_cgst": _aliases("TCS CGST", "TCS CGST Amount"),
    "tcs_sgst": _aliases("TCS SGST", "TCS SGST Amount"),
    "tcs_igst": _aliases("TCS IGST", "TCS IGST Amount"),
    "tds_194o": _aliases(
        "TDS", "TDS 194O", "TDS 194-O", "TDS 194O Amount", "TDS 194-O Amount", "TDS Amount"
    ),
    "bank_settlement_value": _aliases("Bank Settlement Value", "Settlement Value"),
}


def _flipkart_settlement_header(keys: list[str]) -> dict[str, int] | None:
    mapping = _map_headers(keys, _FK_SETTLEMENT_ALIAS_GROUPS)
    if "order_id" not in mapping or "bank_settlement_value" not in mapping:
        return None
    if not any(
        k in mapping
        for k in (
            "payment_date",
            "marketplace_fee",
            "commission",
            "tcs",
            "tcs_cgst",
            "tds_194o",
            "order_item_value",
        )
    ):
        return None
    return mapping


def parse_flipkart_settlement_csv(csv_text: str) -> FlipkartSettlementParseResult:
    """Parse Flipkart payment/settlement CSV with sign-convention detection & exact Decimal."""
    source = "flipkart_settlement_parser"
    text = _prepare_csv_text(csv_text)
    _, header_idx, rows, _, raw_mapping = _locate_header(
        text, _flipkart_settlement_header
    )
    if not isinstance(raw_mapping, dict):
        raise TypeError("Flipkart settlement header mapping must be a dict.")
    idx: dict[str, int] = raw_mapping

    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []

    raw_records: list[dict[str, Any]] = []
    for row_number, row in enumerate(rows[header_idx + 1 :], start=header_idx + 2):
        if _is_summary_or_separator_row(row):
            continue

        payment_date_raw = _cell(row, idx.get("payment_date"))
        try:
            payment_date = parse_marketplace_optional_ist_date(payment_date_raw)
        except ValueError as exc:
            exceptions.append(
                _hard_exception(
                    source,
                    "INVALID_MARKETPLACE_ROW_DATE",
                    f"Row {row_number} payment date is malformed: {exc}",
                    metadata={
                        "row_number": row_number,
                        "payment_date": payment_date_raw,
                    },
                )
            )
            continue

        try:
            order_item_value = _parse_money(_cell(row, idx.get("order_item_value")))
            commission = _parse_money(_cell(row, idx.get("commission")))
            fixed_fee = _parse_money(_cell(row, idx.get("fixed_fee")))
            collection_fee = _parse_money(_cell(row, idx.get("collection_fee")))
            shipping_fee = _parse_money(_cell(row, idx.get("shipping_fee")))
            reverse_shipping_fee = _parse_money(
                _cell(row, idx.get("reverse_shipping_fee"))
            )
            mf_cell = _cell(row, idx.get("marketplace_fee"))
            if mf_cell:
                raw_marketplace_fee = _parse_money(mf_cell)
            else:
                raw_marketplace_fee = (
                    commission
                    + fixed_fee
                    + collection_fee
                    + shipping_fee
                    + reverse_shipping_fee
                )
            raw_marketplace_fee_gst = _parse_money(
                _cell(row, idx.get("marketplace_fee_gst"))
            )
            tcs_cgst_raw = _parse_money(_cell(row, idx.get("tcs_cgst")))
            tcs_sgst_raw = _parse_money(_cell(row, idx.get("tcs_sgst")))
            tcs_igst_raw = _parse_money(_cell(row, idx.get("tcs_igst")))
            tcs_cell = _cell(row, idx.get("tcs"))
            if tcs_cell:
                raw_tcs_total = _parse_money(tcs_cell)
            else:
                raw_tcs_total = tcs_cgst_raw + tcs_sgst_raw + tcs_igst_raw
            raw_tds_194o = _parse_money(_cell(row, idx.get("tds_194o")))
            raw_bank_settlement = _parse_money(
                _cell(row, idx.get("bank_settlement_value"))
            )
        except ValueError as exc:
            exceptions.append(
                _hard_exception(
                    source,
                    "INVALID_MARKETPLACE_ROW_AMOUNT",
                    _bad_amount_text(exc, rows[header_idx], row, idx, row_number, "has malformed amount"),
                    metadata={"row_number": row_number},
                )
            )
            continue

        raw_records.append(
            {
                "row_number": row_number,
                "neft_id": _cell(row, idx.get("neft_id")),
                "payment_date": payment_date,
                "order_id": _cell(row, idx.get("order_id")),
                "order_item_id": _cell(row, idx.get("order_item_id")),
                "order_item_value": order_item_value,
                "raw_fee": raw_marketplace_fee,
                "raw_fee_gst": raw_marketplace_fee_gst,
                "raw_tcs_total": raw_tcs_total,
                "raw_tcs_cgst": tcs_cgst_raw,
                "raw_tcs_sgst": tcs_sgst_raw,
                "raw_tcs_igst": tcs_igst_raw,
                "raw_tds": raw_tds_194o,
                "raw_bank_settlement": raw_bank_settlement,
            }
        )

    # Detect Flipkart sign convention independently per deduction group using sale rows.
    def _detect_settlement_sign(field_name: str) -> Decimal:
        values = [
            rec[field_name]
            for rec in raw_records
            if rec["order_item_value"] > ZERO and rec[field_name] != ZERO
        ]
        if not values:
            values = [rec[field_name] for rec in raw_records if rec[field_name] != ZERO]
        return Decimal("-1") if sum(values, ZERO) < ZERO else Decimal("1")

    fee_sign = _detect_settlement_sign("raw_fee")
    fee_gst_sign = _detect_settlement_sign("raw_fee_gst")
    tcs_sign = _detect_settlement_sign("raw_tcs_total")
    tds_sign = _detect_settlement_sign("raw_tds")

    parsed_rows: list[FlipkartSettlementRow] = []
    total_marketplace_fee = ZERO
    total_marketplace_fee_gst = ZERO
    total_tcs = ZERO
    total_tds_194o = ZERO
    total_bank_settlement = ZERO

    for rec in raw_records:
        marketplace_fee = fee_sign * rec["raw_fee"]
        marketplace_fee_gst = fee_gst_sign * rec["raw_fee_gst"]
        tcs_cgst = tcs_sign * rec["raw_tcs_cgst"]
        tcs_sgst = tcs_sign * rec["raw_tcs_sgst"]
        tcs_igst = tcs_sign * rec["raw_tcs_igst"]
        tcs_total = tcs_sign * rec["raw_tcs_total"]
        tds_194o = tds_sign * rec["raw_tds"]
        order_item_value = rec["order_item_value"]
        bank_settlement_value = rec["raw_bank_settlement"]

        parsed_rows.append(
            FlipkartSettlementRow(
                row_number=rec["row_number"],
                neft_id=rec["neft_id"],
                payment_date=rec["payment_date"],
                order_id=rec["order_id"],
                order_item_id=rec["order_item_id"],
                order_item_value=order_item_value,
                marketplace_fee=marketplace_fee,
                marketplace_fee_gst=marketplace_fee_gst,
                tcs_cgst=tcs_cgst,
                tcs_sgst=tcs_sgst,
                tcs_igst=tcs_igst,
                tcs_total=tcs_total,
                tds_194o=tds_194o,
                bank_settlement_value=bank_settlement_value,
            )
        )
        total_marketplace_fee += marketplace_fee
        total_marketplace_fee_gst += marketplace_fee_gst
        total_tcs += tcs_total
        total_tds_194o += tds_194o
        total_bank_settlement += bank_settlement_value

    if total_marketplace_fee < ZERO:
        msg = (
            f"Net marketplace fee is negative (Rs {total_marketplace_fee}); fee waivers exceed "
            "fee charges."
        )
        exceptions.append(
            _review_exception(
                source,
                "FLIPKART_SETTLEMENT_NEGATIVE_NET_FEE",
                msg,
                amount_diff=abs(total_marketplace_fee),
            )
        )
        warnings.append(f"FLIPKART_SETTLEMENT_NEGATIVE_NET_FEE: {msg}")

    return FlipkartSettlementParseResult(
        safe_end_state=_safe_end_state(exceptions),
        rows=tuple(parsed_rows),
        total_marketplace_fee=total_marketplace_fee,
        total_marketplace_fee_gst=total_marketplace_fee_gst,
        total_tcs=total_tcs,
        total_tds_194o=total_tds_194o,
        total_bank_settlement=total_bank_settlement,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
    )


# ---------------------------------------------------------------------------
# Deterministic Bridges to MultiChannelOrderLine
# ---------------------------------------------------------------------------


def _new_bucket() -> dict[str, Any]:
    return {
        "gross": ZERO,
        "returns": ZERO,
        "net_gst": ZERO,
        "tax_tcs": ZERO,
        "tax_tds": ZERO,
        "tax_fee": ZERO,
        "tax_fee_gst": ZERO,
        "tax_bank": ZERO,
        "buyer_gstins": set(),
        "row_numbers": [],
        "order_ids": set(),
        # settlement-joined accumulators
        "set_fee": ZERO,
        "set_fee_gst": ZERO,
        "set_tcs": ZERO,
        "set_tds": ZERO,
        "set_payout": ZERO,
    }


def _resolve_dispatch_for_line(
    raw_ship_from_state: str, seller_gstin: str, default_dispatch_state: str
) -> str:
    state = _resolve_state(raw_ship_from_state, seller_gstin)
    if not state:
        state = _resolve_state(default_dispatch_state, "")
    return state


def _resolve_buyer_for_line(raw_buyer_state: str, buyer_gstin: str) -> str:
    return _resolve_state(raw_buyer_state, buyer_gstin)


def _clamp_negative_bucket_fields(
    channel_code: str,
    source: str,
    bucket_key: tuple[str, str],
    values: dict[str, Decimal],
    exceptions: list[ReconciliationException],
) -> None:
    disp, buyer = bucket_key
    clamp_specs = (
        ("commission_fee", "NEGATIVE_NET_MARKETPLACE_FEE"),
        ("commission_gst", "NEGATIVE_NET_MARKETPLACE_FEE_GST"),
        ("reported_tcs_deducted", "NEGATIVE_NET_TCS_DEDUCTED"),
        ("reported_tds_194o_deducted", "NEGATIVE_NET_TDS_194O_DEDUCTED"),
    )
    for field_name, code in clamp_specs:
        value = values[field_name]
        if value < ZERO:
            msg = (
                f"{channel_code} bucket {disp}->{buyer}: net {field_name} is negative "
                f"(Rs {value}); clamped to Rs 0.00 for ledger posting and flagged for review."
            )
            exceptions.append(
                _review_exception(
                    source,
                    code,
                    msg,
                    amount_diff=abs(value),
                    metadata={"dispatch_state": disp, "buyer_state": buyer},
                )
            )
            values[field_name] = ZERO


def build_amazon_multichannel_lines(
    mtr: AmazonMTRParseResult,
    settlement: AmazonSettlementParseResult | None = None,
    *,
    default_dispatch_state: str = "",
) -> tuple[list[MultiChannelOrderLine], list[ReconciliationException]]:
    """Group Amazon MTR rows by (dispatch_state, buyer_state) and join settlement if provided."""
    source = "amazon_marketplace_bridge"
    exceptions: list[ReconciliationException] = []
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    order_index: dict[str, tuple[str, str]] = {}

    for row in mtr.rows:
        disp_state = _resolve_dispatch_for_line(
            row.ship_from_state, row.seller_gstin, default_dispatch_state
        )
        if not disp_state or disp_state not in VALID_STATE_CODES:
            exceptions.append(
                _hard_exception(
                    source,
                    "MISSING_DISPATCH_WAREHOUSE_STATE",
                    f"Row {row.row_number} (order '{row.order_id}') is missing a valid dispatch/"
                    f"warehouse state (got '{row.ship_from_state}').",
                    metadata={
                        "row_number": row.row_number,
                        "order_id": row.order_id,
                        "ship_from_state": row.ship_from_state,
                    },
                )
            )
            continue
        buyer_state = _resolve_buyer_for_line(row.ship_to_state, row.buyer_gstin)
        if not buyer_state or buyer_state not in VALID_STATE_CODES:
            exceptions.append(
                _hard_exception(
                    source,
                    "MISSING_BUYER_STATE",
                    f"Row {row.row_number} (order '{row.order_id}') is missing a valid buyer "
                    f"state (got '{row.ship_to_state}').",
                    metadata={
                        "row_number": row.row_number,
                        "order_id": row.order_id,
                        "ship_to_state": row.ship_to_state,
                    },
                )
            )
            continue

        bucket_key = (disp_state, buyer_state)
        b = buckets.setdefault(bucket_key, _new_bucket())
        if row.taxable_value > ZERO:
            b["gross"] += row.taxable_value
        elif row.taxable_value < ZERO:
            b["returns"] += abs(row.taxable_value)
        b["net_gst"] += row.total_tax
        b["tax_tcs"] += row.tcs_amount
        if row.buyer_gstin.strip():
            b["buyer_gstins"].add(row.buyer_gstin.strip().upper())
        b["row_numbers"].append(row.row_number)
        order_key = normalize_order_id(row.order_id)
        if order_key:
            b["order_ids"].add(order_key)
            order_index.setdefault(order_key, bucket_key)

    if settlement is not None:
        unmatched_by_order: dict[str, Decimal] = {}
        account_level_total = ZERO
        account_level_count = 0
        for srow in settlement.rows:
            order_key = normalize_order_id(srow.order_id)
            if not order_key:
                account_level_total += srow.amount
                account_level_count += 1
                continue
            lookup_bucket = order_index.get(order_key)
            if lookup_bucket is None:
                unmatched_by_order[order_key] = (
                    unmatched_by_order.get(order_key, ZERO) + abs(srow.amount)
                )
                continue
            b = buckets[lookup_bucket]
            category = srow.category
            if category == "commission_fee":
                b["set_fee"] -= srow.amount
            elif category == "commission_gst":
                b["set_fee_gst"] -= srow.amount
            elif category in {"tcs_cgst", "tcs_sgst", "tcs_igst", "tcs_other"}:
                b["set_tcs"] -= srow.amount
            elif category == "tds_194o":
                b["set_tds"] -= srow.amount
            b["set_payout"] += srow.amount

        if account_level_count > 0:
            msg = (
                f"Amazon settlement has {account_level_count} account-level non-order row(s) "
                f"totalling Rs {account_level_total} (storage/ad/other); surfaced for review "
                "without fabricating an order mapping."
            )
            exceptions.append(
                _review_exception(
                    source,
                    "AMAZON_SETTLEMENT_ACCOUNT_LEVEL_ADJUSTMENT",
                    msg,
                    amount_diff=abs(account_level_total),
                    metadata={"row_count": account_level_count},
                )
            )
        for order_key in sorted(unmatched_by_order):
            amt = unmatched_by_order[order_key]
            msg = (
                f"Amazon settlement order '{order_key}' was not found in the MTR tax report "
                f"(cash movement Rs {amt}); review for missing invoice/period cutoff."
            )
            exceptions.append(
                _review_exception(
                    source,
                    "AMAZON_SETTLEMENT_UNMATCHED_ORDER",
                    msg,
                    amount_diff=abs(amt),
                    metadata={"order_id": order_key},
                )
            )

    sorted_keys = sorted(buckets.keys())
    # Carry summary TCS when manually constructed rows did not populate row-level TCS.
    if settlement is None and buckets:
        bucket_tcs_sum = sum((buckets[k]["tax_tcs"] for k in sorted_keys), ZERO)
        if bucket_tcs_sum == ZERO and mtr.tcs_reported_in_mtr != ZERO:
            buckets[sorted_keys[0]]["tax_tcs"] = mtr.tcs_reported_in_mtr

    lines: list[MultiChannelOrderLine] = []
    for idx_no, bucket_key in enumerate(sorted_keys, start=1):
        disp_state, buyer_state = bucket_key
        b = buckets[bucket_key]
        if settlement is not None:
            fee = b["set_fee"]
            fee_gst = b["set_fee_gst"]
            reported_tcs = b["set_tcs"]
            reported_tds = b["set_tds"]
            net_payout = b["set_payout"]
        else:
            fee = ZERO
            fee_gst = ZERO
            reported_tcs = b["tax_tcs"]
            reported_tds = ZERO
            net_payout = ZERO
        field_values = {
            "commission_fee": fee,
            "commission_gst": fee_gst,
            "reported_tcs_deducted": reported_tcs,
            "reported_tds_194o_deducted": reported_tds,
        }
        _clamp_negative_bucket_fields(
            "AMZ", source, bucket_key, field_values, exceptions
        )
        buyer_gstins = b["buyer_gstins"]
        buyer_gstin = next(iter(buyer_gstins)) if len(buyer_gstins) == 1 else ""
        lines.append(
            MultiChannelOrderLine(
                line_id=f"AMZ-{disp_state}-{buyer_state}-{idx_no:02d}",
                channel=SalesChannel.AMAZON_IN,
                operating_model=ChannelOperatingModel.ECO_MARKETPLACE,
                is_stock_transfer=False,
                dispatch_warehouse_state=disp_state,
                buyer_state=buyer_state,
                buyer_gstin=buyer_gstin,
                gross_taxable_value=b["gross"],
                returns_taxable_value=b["returns"],
                net_gst_amount=b["net_gst"],
                commission_fee=field_values["commission_fee"],
                commission_gst=field_values["commission_gst"],
                reported_tcs_deducted=field_values["reported_tcs_deducted"],
                reported_tds_194o_deducted=field_values["reported_tds_194o_deducted"],
                po_short_receipt_deduction=ZERO,
                net_payout_received=net_payout,
                irn_generated=False,
            )
        )

    return lines, exceptions


def build_flipkart_multichannel_lines(
    sales: FlipkartSalesParseResult,
    settlement: FlipkartSettlementParseResult | None = None,
    *,
    default_dispatch_state: str = "",
) -> tuple[list[MultiChannelOrderLine], list[ReconciliationException]]:
    """Group Flipkart sales rows by (dispatch_state, buyer_state) and join settlement if provided."""
    source = "flipkart_marketplace_bridge"
    exceptions: list[ReconciliationException] = []
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    order_index: dict[str, tuple[str, str]] = {}
    order_item_index: dict[tuple[str, str], tuple[str, str]] = {}

    for row in sales.rows:
        disp_state = _resolve_dispatch_for_line(
            row.ship_from_state, row.seller_gstin, default_dispatch_state
        )
        if not disp_state or disp_state not in VALID_STATE_CODES:
            exceptions.append(
                _hard_exception(
                    source,
                    "MISSING_DISPATCH_WAREHOUSE_STATE",
                    f"Row {row.row_number} (order '{row.order_id}') is missing a valid dispatch/"
                    f"warehouse state (got '{row.ship_from_state}').",
                    metadata={
                        "row_number": row.row_number,
                        "order_id": row.order_id,
                        "ship_from_state": row.ship_from_state,
                    },
                )
            )
            continue
        buyer_state = _resolve_buyer_for_line(row.delivery_state, row.buyer_gstin)
        if not buyer_state or buyer_state not in VALID_STATE_CODES:
            exceptions.append(
                _hard_exception(
                    source,
                    "MISSING_BUYER_STATE",
                    f"Row {row.row_number} (order '{row.order_id}') is missing a valid buyer "
                    f"state (got '{row.delivery_state}').",
                    metadata={
                        "row_number": row.row_number,
                        "order_id": row.order_id,
                        "delivery_state": row.delivery_state,
                    },
                )
            )
            continue

        bucket_key = (disp_state, buyer_state)
        b = buckets.setdefault(bucket_key, _new_bucket())
        if row.taxable_value > ZERO:
            b["gross"] += row.taxable_value
        elif row.taxable_value < ZERO:
            b["returns"] += abs(row.taxable_value)
        b["net_gst"] += row.total_tax
        b["tax_tcs"] += row.tcs_total
        b["tax_tds"] += row.tds_194o_amount
        if sales.has_settlement_columns:
            b["tax_fee"] += row.marketplace_fee
            b["tax_fee_gst"] += row.marketplace_fee_gst
            if row.bank_settlement_value is not None:
                b["tax_bank"] += row.bank_settlement_value
        if row.buyer_gstin.strip():
            b["buyer_gstins"].add(row.buyer_gstin.strip().upper())
        b["row_numbers"].append(row.row_number)
        order_key = normalize_order_id(row.order_id)
        if order_key:
            b["order_ids"].add(order_key)
            order_index.setdefault(order_key, bucket_key)
            item_key = normalize_order_id(row.order_item_id)
            if item_key:
                order_item_index.setdefault((order_key, item_key), bucket_key)

    if settlement is not None:
        unmatched_by_order: dict[str, Decimal] = {}
        account_level_total = ZERO
        account_level_count = 0
        for srow in settlement.rows:
            order_key = normalize_order_id(srow.order_id)
            if not order_key:
                account_level_total += srow.bank_settlement_value
                account_level_count += 1
                continue
            srow_item_key = normalize_order_id(srow.order_item_id)
            lookup_bucket = (
                order_item_index.get((order_key, srow_item_key))
                if srow_item_key
                else None
            )
            if lookup_bucket is None:
                lookup_bucket = order_index.get(order_key)
            if lookup_bucket is None:
                unmatched_by_order[order_key] = (
                    unmatched_by_order.get(order_key, ZERO)
                    + abs(srow.bank_settlement_value)
                )
                continue
            b = buckets[lookup_bucket]
            b["set_fee"] += srow.marketplace_fee
            b["set_fee_gst"] += srow.marketplace_fee_gst
            b["set_tcs"] += srow.tcs_total
            b["set_tds"] += srow.tds_194o
            b["set_payout"] += srow.bank_settlement_value

        if account_level_count > 0:
            msg = (
                f"Flipkart settlement has {account_level_count} account-level non-order row(s) "
                f"totalling bank settlement Rs {account_level_total}; surfaced for review "
                "without fabricating an order mapping."
            )
            exceptions.append(
                _review_exception(
                    source,
                    "FLIPKART_SETTLEMENT_ACCOUNT_LEVEL_ADJUSTMENT",
                    msg,
                    amount_diff=abs(account_level_total),
                    metadata={"row_count": account_level_count},
                )
            )
        for order_key in sorted(unmatched_by_order):
            amt = unmatched_by_order[order_key]
            msg = (
                f"Flipkart settlement order '{order_key}' was not found in the sales/tax report "
                f"(bank settlement Rs {amt}); review for missing invoice/period cutoff."
            )
            exceptions.append(
                _review_exception(
                    source,
                    "FLIPKART_SETTLEMENT_UNMATCHED_ORDER",
                    msg,
                    amount_diff=abs(amt),
                    metadata={"order_id": order_key},
                )
            )

    sorted_keys = sorted(buckets.keys())

    if settlement is None and buckets:
        first_key = sorted_keys[0]
        if sum((buckets[k]["tax_tcs"] for k in sorted_keys), ZERO) == ZERO:
            if sales.tcs_total != ZERO:
                buckets[first_key]["tax_tcs"] = sales.tcs_total
        if sum((buckets[k]["tax_tds"] for k in sorted_keys), ZERO) == ZERO:
            if sales.tds_194o_total != ZERO:
                buckets[first_key]["tax_tds"] = sales.tds_194o_total
        if sales.has_settlement_columns:
            if sum((buckets[k]["tax_fee"] for k in sorted_keys), ZERO) == ZERO:
                if sales.marketplace_fee_total != ZERO:
                    buckets[first_key]["tax_fee"] = sales.marketplace_fee_total
            if sum((buckets[k]["tax_fee_gst"] for k in sorted_keys), ZERO) == ZERO:
                if sales.marketplace_fee_gst_total != ZERO:
                    buckets[first_key]["tax_fee_gst"] = sales.marketplace_fee_gst_total
            if sum((buckets[k]["tax_bank"] for k in sorted_keys), ZERO) == ZERO:
                if sales.bank_settlement_total != ZERO:
                    buckets[first_key]["tax_bank"] = sales.bank_settlement_total

    lines: list[MultiChannelOrderLine] = []
    for idx_no, bucket_key in enumerate(sorted_keys, start=1):
        disp_state, buyer_state = bucket_key
        b = buckets[bucket_key]
        if settlement is not None:
            fee = b["set_fee"]
            fee_gst = b["set_fee_gst"]
            reported_tcs = b["set_tcs"]
            reported_tds = b["set_tds"]
            net_payout = b["set_payout"]
        else:
            reported_tcs = b["tax_tcs"]
            reported_tds = b["tax_tds"]
            if sales.has_settlement_columns:
                fee = b["tax_fee"]
                fee_gst = b["tax_fee_gst"]
                net_payout = b["tax_bank"]
            else:
                fee = ZERO
                fee_gst = ZERO
                net_payout = ZERO
        field_values = {
            "commission_fee": fee,
            "commission_gst": fee_gst,
            "reported_tcs_deducted": reported_tcs,
            "reported_tds_194o_deducted": reported_tds,
        }
        _clamp_negative_bucket_fields(
            "FLK", source, bucket_key, field_values, exceptions
        )
        buyer_gstins = b["buyer_gstins"]
        buyer_gstin = next(iter(buyer_gstins)) if len(buyer_gstins) == 1 else ""
        lines.append(
            MultiChannelOrderLine(
                line_id=f"FLK-{disp_state}-{buyer_state}-{idx_no:02d}",
                channel=SalesChannel.FLIPKART,
                operating_model=ChannelOperatingModel.ECO_MARKETPLACE,
                is_stock_transfer=False,
                dispatch_warehouse_state=disp_state,
                buyer_state=buyer_state,
                buyer_gstin=buyer_gstin,
                gross_taxable_value=b["gross"],
                returns_taxable_value=b["returns"],
                net_gst_amount=b["net_gst"],
                commission_fee=field_values["commission_fee"],
                commission_gst=field_values["commission_gst"],
                reported_tcs_deducted=field_values["reported_tcs_deducted"],
                reported_tds_194o_deducted=field_values["reported_tds_194o_deducted"],
                po_short_receipt_deduction=ZERO,
                net_payout_received=net_payout,
                irn_generated=False,
            )
        )

    return lines, exceptions
