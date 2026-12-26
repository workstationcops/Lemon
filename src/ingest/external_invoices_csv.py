"""Deterministic external GST invoice app file reader (Unicommerce, EasyEcom, Shopify invoice apps).

Reads CSV/TSV (and XLSX converted to CSV) exports from external OMS / GST invoicing tools
so GSTR-1, Credit Notes, Tally XML, and CA Audit Packs match the brand's issued GST invoice
numbers 100%. Pure exact Decimal, zero AI/HTTP imports, zero floats.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from src.engine.gst import validate_gstin
from src.engine.reconcile_sales import sanitize_gst_invoice_number
from src.ingest.marketplace_csv import (
    MAX_MARKETPLACE_CSV_BYTES,
    _cell,
    _hard_exception,
    _is_summary_or_separator_row,
    _locate_header,
    _map_headers_best_first,
    _names,
    _prepare_csv_text,
    _review_exception,
    _safe_end_state,
)
from src.ingest.shopify_csv import normalize_order_id, parse_optional_ist_date
from src.schema import (
    ExternalInvoiceApp,
    ExternalInvoiceImportResult,
    ExternalInvoiceMapping,
    MAX_SAFE_MONEY,
    ReconciliationException,
    SafeEndState,
)

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
_CURRENCY_RE = re.compile(r"(?:\u20b9|\binr\b|\brs\.?)", re.IGNORECASE)

# Best name first: a file with several order columns is read by the one the shop knows.
_INVOICE_APP_ALIASES: dict[str, tuple[str, ...]] = {
    "order_id": _names(
        # The order number the shop knows comes first, the app's own code last.
        "display order code", "order name", "shopify order name", "marketplace order id",
        "channel order no", "channel order id", "external order id", "reference code",
        "order number", "order no", "order id", "shopify order id", "sale order code",
    ),
    "invoice_number": _names(
        "invoice code", "invoice number", "invoice no", "tax invoice no",
        "tax invoice number", "gst invoice no", "gst invoice number",
        "bill number", "bill no", "document number", "doc no",
    ),
    "invoice_date": _names(
        "invoice date", "gst invoice date", "tax invoice date", "invoice created",
        "invoice created date", "document date", "doc date", "created date", "order date",
    ),
    "credit_note_no": _names(
        "return invoice code", "credit note no", "credit note number",
        "return invoice no", "return invoice number", "cn no", "cn number", "refund invoice no",
    ),
    "credit_note_date": _names(
        "return invoice date", "credit note date", "cn date", "return date",
    ),
    "buyer_gstin": _names(
        "customer gstin", "buyer gstin", "recipient gstin", "billing gstin",
        "party gstin", "gstin",
    ),
    "invoice_status": _names("invoice status", "status", "order status", "sale order item status"),
    "hsn_code": _names("hsn code", "hsn", "hsn sac"),
    "channel": _names("channel", "channel name", "source", "marketplace", "store"),
    "invoice_total": _names(
        "invoice total", "total", "total amount", "invoice amount", "grand total",
        "final invoice amount", "invoice value", "selling price",
    ),
}

_UNICOMMERCE_HINTS = frozenset({"display order code", "sale order code", "invoice code", "return invoice code"})
_EASYECOM_HINTS = frozenset({"reference code", "marketplace order id", "easyecom order id", "mp alias"})
_SHOPIFY_APP_HINTS = frozenset({"order name", "shopify order id", "shopify order name", "gst invoice no", "tax invoice no"})


def _parse_optional_money(raw: str) -> Decimal | None:
    cleaned = (raw or "").replace("\u00a0", " ").strip()
    if not cleaned or cleaned in {"-", "--", "NA", "N/A", "null"}:
        return None
    cleaned = _CURRENCY_RE.sub("", cleaned).replace(",", "").strip()
    if not cleaned:
        return None
    try:
        val = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not val.is_finite() or abs(val) > MAX_SAFE_MONEY:
        return None
    return val.quantize(PAISE, rounding=ROUND_HALF_UP)


def _recognize_invoice_header(keys: list[str]) -> dict[str, int] | None:
    cols = _map_headers_best_first(keys, _INVOICE_APP_ALIASES)
    if cols.get("order_id") is not None and cols.get("invoice_number") is not None:
        return cols
    return None


def _detect_app_from_headers(
    keys: list[str],
    explicit_app: ExternalInvoiceApp | None = None,
    filename: str = "",
) -> ExternalInvoiceApp:
    if explicit_app is not None:
        return explicit_app
    key_set = set(keys)
    low_name = (filename or "").lower()
    if key_set & _UNICOMMERCE_HINTS or "unicommerce" in low_name or "uniware" in low_name:
        return ExternalInvoiceApp.UNICOMMERCE
    if key_set & _EASYECOM_HINTS or "easyecom" in low_name:
        return ExternalInvoiceApp.EASYECOM
    if key_set & _SHOPIFY_APP_HINTS or "shopify" in low_name or "gst_invoice" in low_name:
        return ExternalInvoiceApp.SHOPIFY_INVOICE_APP
    return ExternalInvoiceApp.GENERIC


def parse_external_invoices_csv(
    csv_text: str,
    *,
    source_app: ExternalInvoiceApp | None = None,
    filename: str = "",
) -> ExternalInvoiceImportResult:
    """Parse external GST invoice register CSV into deduplicated order->invoice mappings."""
    source = "external_invoices_csv"
    text = _prepare_csv_text(csv_text)
    if len(text.encode("utf-8")) > MAX_MARKETPLACE_CSV_BYTES:
        raise ValueError("External invoice CSV exceeds maximum allowed size of 10 MB.")

    _, header_idx, all_rows, keys, cols = _locate_header(text, _recognize_invoice_header)
    detected_app = _detect_app_from_headers(keys, source_app, filename)

    by_order: dict[str, ExternalInvoiceMapping] = {}
    invoice_owner: dict[str, str] = {}
    split_orders: dict[str, tuple[str, list[str]]] = {}
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []
    rows_parsed = 0
    cancelled_rows = 0

    for offset, raw_row in enumerate(all_rows[header_idx + 1 :], start=header_idx + 2):
        if _is_summary_or_separator_row(raw_row):
            continue
        raw_order = _cell(raw_row, cols.get("order_id"))
        raw_inv = _cell(raw_row, cols.get("invoice_number"))
        if not raw_order and not raw_inv:
            continue
        rows_parsed += 1

        order_key = normalize_order_id(raw_order)
        if not order_key:
            exceptions.append(
                _review_exception(
                    source,
                    "EXTERNAL_INVOICE_MISSING_ORDER_ID",
                    f"Row {offset}: invoice '{raw_inv}' is missing an order ID and was skipped.",
                    metadata={"row_number": offset, "invoice_number": raw_inv},
                )
            )
            continue
        if not raw_inv:
            exceptions.append(
                _review_exception(
                    source,
                    "EXTERNAL_INVOICE_MISSING_NUMBER",
                    f"Row {offset}: order '{raw_order}' has a blank invoice number and was skipped.",
                    metadata={"row_number": offset, "order_id": raw_order},
                )
            )
            continue

        status = _cell(raw_row, cols.get("invoice_status")).lower()
        if "cancel" in status and "return" not in status:
            # A cancelled invoice is not reported. The order may have a new one in this file.
            cancelled_rows += 1
            continue

        legal_inv = sanitize_gst_invoice_number(raw_inv)
        if len(raw_inv) > 16:
            warnings.append(
                f"Row {offset}: invoice number '{raw_inv}' exceeds 16 characters (GST Rule 46) — shortened to '{legal_inv}'."
            )

        # Fail closed if two DIFFERENT orders claim the exact same invoice number
        inv_upper = legal_inv.upper()
        prior_owner = invoice_owner.get(inv_upper)
        if prior_owner is not None and prior_owner != order_key:
            exceptions.append(
                _hard_exception(
                    source,
                    "DUPLICATE_EXTERNAL_INVOICE_NO",
                    (
                        f"Invoice number '{legal_inv}' appears on two different orders "
                        f"({prior_owner} and {order_key}). Fix the export before importing."
                    ),
                    metadata={
                        "row_number": offset,
                        "invoice_number": legal_inv,
                        "order_a": prior_owner,
                        "order_b": order_key,
                    },
                )
            )
            continue
        invoice_owner[inv_upper] = order_key

        inv_date: date | None = None
        raw_dt = _cell(raw_row, cols.get("invoice_date"))
        if raw_dt:
            try:
                inv_date = parse_optional_ist_date(raw_dt)
            except ValueError:
                warnings.append(f"Row {offset}: ignored unreadable invoice date '{raw_dt}'.")

        raw_cn = _cell(raw_row, cols.get("credit_note_no"))
        legal_cn = sanitize_gst_invoice_number(raw_cn) if raw_cn else ""
        cn_date: date | None = None
        raw_cn_dt = _cell(raw_row, cols.get("credit_note_date"))
        if raw_cn_dt:
            try:
                cn_date = parse_optional_ist_date(raw_cn_dt)
            except ValueError:
                warnings.append(f"Row {offset}: ignored unreadable credit note date '{raw_cn_dt}'.")

        buyer_gstin = _cell(raw_row, cols.get("buyer_gstin")).upper()
        if buyer_gstin and not validate_gstin(buyer_gstin).valid:
            warnings.append(
                f"Row {offset}: ignored invalid buyer GSTIN '{buyer_gstin}' on invoice {legal_inv}."
            )
            buyer_gstin = ""

        hsn_code = _cell(raw_row, cols.get("hsn_code"))
        channel = _cell(raw_row, cols.get("channel"))
        inv_total = _parse_optional_money(_cell(raw_row, cols.get("invoice_total")))

        existing = by_order.get(order_key)
        if existing is not None:
            # Multi-line invoice for same order: keep first invoice no, sum total if present, preserve CN
            if existing.invoice_number.upper() != inv_upper:
                _, numbers = split_orders.setdefault(
                    order_key, (raw_order, [existing.invoice_number])
                )
                if legal_inv not in numbers:
                    numbers.append(legal_inv)
                continue
            combined_total = (
                (existing.invoice_total + inv_total).quantize(PAISE, rounding=ROUND_HALF_UP)
                if (existing.invoice_total is not None and inv_total is not None)
                else (existing.invoice_total if existing.invoice_total is not None else inv_total)
            )
            by_order[order_key] = existing.model_copy(
                update={
                    "credit_note_no": existing.credit_note_no or legal_cn,
                    "credit_note_date": existing.credit_note_date or cn_date,
                    "buyer_gstin": existing.buyer_gstin or buyer_gstin,
                    "hsn_code": existing.hsn_code or hsn_code,
                    "invoice_total": combined_total,
                }
            )
        else:
            by_order[order_key] = ExternalInvoiceMapping(
                order_id=raw_order,
                order_key=order_key,
                source_app=detected_app,
                invoice_number=legal_inv,
                raw_invoice_number=raw_inv,
                invoice_date=inv_date,
                credit_note_no=legal_cn,
                credit_note_date=cn_date,
                buyer_gstin=buyer_gstin,
                hsn_code=hsn_code,
                channel=channel,
                invoice_total=inv_total,
                row_number=offset,
            )

    # An order sent in two parcels can have two invoices. One order holds one number, so these
    # wait for the founder, and the other invoice numbers of the file are still saved.
    for order_key, (raw_order, numbers) in split_orders.items():
        by_order.pop(order_key, None)
        exceptions.append(
            _review_exception(
                source,
                "ORDER_HAS_TWO_INVOICES",
                f"Order '{raw_order}' has {len(numbers)} invoice numbers ({', '.join(numbers)}). "
                "Lemon did not pick one. Tell your CA, so both go in the return.",
                metadata={"order_id": raw_order, "invoice_numbers": numbers},
            )
        )
    if cancelled_rows:
        noun = "invoice was" if cancelled_rows == 1 else "invoices were"
        warnings.append(f"{cancelled_rows} cancelled {noun} left out.")

    if not by_order and not exceptions and not cancelled_rows:
        exceptions.append(
            _review_exception(
                source,
                "EMPTY_EXTERNAL_INVOICE_FILE",
                "No order-to-invoice rows were found in the uploaded invoice file.",
            )
        )

    final_state = _safe_end_state(exceptions)
    app_label = {
        ExternalInvoiceApp.UNICOMMERCE: "Unicommerce",
        ExternalInvoiceApp.EASYECOM: "EasyEcom",
        ExternalInvoiceApp.SHOPIFY_INVOICE_APP: "Shopify invoice app",
        ExternalInvoiceApp.GENERIC: "external invoice file",
    }[detected_app]

    summary = (
        exceptions[0].narration
        if final_state == SafeEndState.HARD_INTEGRITY_BLOCK and exceptions
        else f"Read {len(by_order)} invoice number(s) from {app_label}."
    )
    return ExternalInvoiceImportResult(
        safe_end_state=final_state,
        detected_app=detected_app,
        rows_parsed=rows_parsed,
        mappings=tuple(by_order.values()),
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
        plain_english_summary=summary,
    )
