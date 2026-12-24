"""Deterministic Blinkit, Zepto, Meesho & Nykaa CSV/TSV sales and settlement parsers.

Pure exact-Decimal ingestion (zero AI/HTTP imports, zero float() or float literals).
Supports real-world Indian quick-commerce (B2B outright PO) and marketplace (ECO 0.5% TCS)
portal exports including multi-line preamble headers, BOM, ₹/comma amounts, IST dates,
returns/RTV/credit notes, cancelled-row skipping, and PO short-receipt deductions.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re
from typing import Any

from src.engine.gst import GST_STATE_PREFIX_MAP, VALID_STATE_CODES, validate_gstin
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
from src.ingest.shopify_csv import (
    normalize_order_id,
    normalize_state_code,
    parse_ist_date,
    parse_optional_ist_date,
)
from src.schema import (
    ChannelOperatingModel,
    ChannelSalesParseResult,
    ChannelSalesRow,
    ChannelSettlementParseResult,
    ChannelSettlementRow,
    MAX_SAFE_MONEY,
    MultiChannelOrderLine,
    ReconciliationException,
    SalesChannel,
)

ZERO = Decimal("0.00")
ONE = Decimal("1")
TWO = Decimal("2")
HUNDRED = Decimal("100")
PAISE = Decimal("0.01")
_CURRENCY_RE = re.compile(r"(?:\u20b9|\binr\b|\brs\.?)", re.IGNORECASE)
_SPACE_RE = re.compile(r"\s+")

_CHANNEL_DISPLAY: dict[SalesChannel, str] = {
    SalesChannel.BLINKIT_B2B_PO: "Blinkit",
    SalesChannel.ZEPTO_B2B_PO: "Zepto",
    SalesChannel.MEESHO: "Meesho",
    SalesChannel.NYKAA: "Nykaa",
}

# Best name first: a file with both an order date and an invoice date is read by the invoice date.
_SALES_ALIASES: dict[str, tuple[str, ...]] = {
    "seller_gstin": _names(
        "seller gstin", "supplier gstin", "vendor gstin", "brand gstin", "from gstin", "gstin"
    ),
    "buyer_gstin": _names(
        "buyer gstin", "customer gstin", "receiver gstin", "recipient gstin",
        "blinkit gstin", "hands on trades gstin", "zepto gstin", "kiranakart gstin",
        "nykaa gstin", "bill to gstin", "party gstin", "po buyer gstin",
    ),
    "order_id": _names(
        "sub order num", "sub order no", "sub order number", "suborder no", "nykaa order no",
        "order id", "order no", "order number", "order num", "channel order id", "shipment id",
    ),
    "po_number": _names(
        "po number", "po no", "purchase order no", "purchase order number",
        "blinkit po", "zepto po", "grn number", "grn no",
    ),
    "invoice_number": _names(
        "invoice number", "invoice no", "tax invoice number", "tax invoice no",
        "vendor invoice no", "vendor invoice number", "document number", "doc no",
        "bill no", "bill number",
    ),
    "invoice_date": _names(
        "invoice date", "tax invoice date", "document date", "doc date", "billing date",
        "grn date", "order date", "date",
    ),
    "return_date": _names("cancel return date"),
    "credit_note_no": _names(
        "credit note no", "credit note number", "cn no", "cn number", "rtv no", "rtv number",
    ),
    "credit_note_date": _names("credit note date", "cn date", "return date", "rtv date"),
    "report_month": _names("month number"),
    "report_year": _names("financial year"),
    "sku": _names(
        "sku", "sku code", "item code", "product id", "style code", "ean", "fsn", "asin", "catalog id",
    ),
    "hsn_code": _names("hsn code", "hsn", "hsn sac", "sac code"),
    "quantity": _names(
        "accepted qty", "quantity", "qty", "invoiced qty", "billed qty", "grn qty", "units",
    ),
    "ship_from_state": _names(
        "ship from state", "dispatch state", "warehouse state", "origin state",
        "supplier state", "seller state", "from state",
    ),
    "ship_to_state": _names(
        "place of supply", "pos", "ship to state", "end customer state new", "end customer state",
        "customer state", "delivery state", "destination state", "buyer state",
        "dark store state", "facility state", "to state", "state",
    ),
    "taxable_value": _names(
        "total taxable sale value", "net taxable value", "taxable value", "taxable amount",
        "taxable sale value", "assessable value", "tax exclusive gross", "basic amount",
        "base amount", "tcs taxable amount",
    ),
    "taxable_shipping": _names("taxable shipping", "shipping taxable value"),
    "gst_rate": _names("gst rate", "tax rate", "gst percentage", "gst pct", "igst rate", "gst"),
    "cgst": _names("cgst amount", "cgst", "cgst tax", "central tax"),
    "sgst": _names("sgst amount", "sgst", "sgst tax", "utgst", "sgst utgst", "state tax"),
    "igst": _names("igst amount", "igst", "igst tax", "integrated tax"),
    "cess": _names("cess amount", "cess", "compensation cess"),
    "total_tax": _names("total tax", "gst amount", "tax amount", "total gst"),
    "invoice_amount": _names(
        "total invoice value", "invoice amount", "invoice value", "invoice total",
        "final invoice amount", "total amount", "grand total", "gross amount",
    ),
    "tcs_amount": _names("tcs amount", "tcs", "tcs total", "eco tcs"),
    "tds_194o": _names("tds 194o amount", "tds 194o", "tds amount", "tds"),
    "short_receipt": _names(
        "short receipt", "shortage deduction", "shortage amount", "debit note amount",
        "fill rate penalty", "po deduction", "short supply",
    ),
}
# What happened to the row. Every one of these columns is read, because a file can say
# "B2C" in one of them and "Credit Note" in another.
_EVENT_HEADERS = _names(
    "transaction type", "event type", "document type", "doc type", "type",
    "order status", "sub order status", "live order status", "status",
)
_REASON_HEADERS = _names("reason", "reason for credit entry")

_SETTLEMENT_ALIASES: dict[str, tuple[str, ...]] = {
    "utr_or_ref": _names(
        "utr", "utr number", "neft id", "neft reference", "payment reference", "payment ref",
        "transaction id", "settlement id", "settlement ref", "remittance ref", "bank ref",
    ),
    "payment_date": _names(
        "payment date", "settlement date", "remittance date", "payout date",
        "credited date", "transfer date", "date",
    ),
    "order_or_po_id": _names(
        "sub order no", "sub order num", "sub order number", "order id", "order no", "order number",
        "po number", "po no", "purchase order no", "reference id",
    ),
    "invoice_number": _names(
        "invoice number", "invoice no", "tax invoice no", "vendor invoice no", "bill no",
    ),
    "gross_amount": _names(
        "gross amount", "gross value", "invoice amount", "order value", "sale amount",
        "product sales", "order item value", "total sale amount",
    ),
    "commission_fee": _names(
        "commission", "meesho commission", "platform fee", "marketplace fee",
        "selling fee", "shipping charge", "commission fee", "service fee",
    ),
    "commission_gst": _names(
        "commission gst", "gst on fee", "gst on fees", "marketplace fee gst",
        "platform fee gst", "tax on commission",
    ),
    "tcs_deducted": _names("tcs", "tcs amount", "tcs deducted", "gst tcs"),
    "tds_deducted": _names("tds", "tds amount", "tds 194o", "tds deducted"),
    "short_receipt": _names(
        "short receipt", "shortage", "shortage deduction", "fill rate penalty",
        "debit note", "deductions", "claims deduction", "po short receipt",
    ),
    "net_payout": _names(
        "final settlement amount", "net settlement", "net payout", "payout amount",
        "net paid", "bank settlement value", "settlement amount", "paid amount",
        "remitted amount", "net payable",
    ),
}


def _q(val: Decimal) -> Decimal:
    return val.quantize(PAISE, rounding=ROUND_HALF_UP)


def _parse_money(raw: str, *, field_name: str, row_number: int) -> Decimal:
    cleaned = (raw or "").replace("\u00a0", " ").strip()
    if not cleaned or cleaned in {"-", "--", "NA", "N/A", "null", "None"}:
        return ZERO
    neg = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        neg = True
        cleaned = cleaned[1:-1].strip()
    cleaned = _CURRENCY_RE.sub("", cleaned).replace(",", "").replace("%", "").strip()
    if not cleaned:
        return ZERO
    try:
        val = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(
            f"Row {row_number}: '{raw}' in '{field_name}' is not a valid number."
        ) from exc
    if not val.is_finite() or abs(val) > MAX_SAFE_MONEY:
        raise ValueError(
            f"Row {row_number}: '{raw}' in '{field_name}' exceeds safe Rupee bounds."
        )
    if neg:
        val = -abs(val)
    return _q(val)


def _parse_qty(raw: str) -> Decimal:
    cleaned = (raw or "").replace(",", "").strip()
    if not cleaned or cleaned in {"-", "NA", "N/A"}:
        return ONE
    try:
        val = Decimal(cleaned)
    except InvalidOperation:
        return ONE
    if not val.is_finite() or val == ZERO:
        return ONE
    return abs(val)


def _state_from_text_or_gstin(raw_state: str, gstin: str = "") -> str:
    cleaned = (raw_state or "").strip()
    if cleaned:
        norm = normalize_state_code(cleaned)
        if norm in VALID_STATE_CODES:
            return norm
        if cleaned[:2].isdigit() and cleaned[:2] in GST_STATE_PREFIX_MAP:
            return GST_STATE_PREFIX_MAP[cleaned[:2]][0]
    g = (gstin or "").strip().upper()
    if len(g) >= 2 and g[:2] in GST_STATE_PREFIX_MAP:
        return GST_STATE_PREFIX_MAP[g[:2]][0]
    return ""


_RETURN_WORDS = frozenset(
    {"return", "returned", "returns", "rto", "rtv", "refund", "refunded", "crn", "cn"}
)
_RETURN_PHRASES = ("credit note", "credit invoice", "debit note")
_UNDONE_WORDS = frozenset({"cancelled", "canceled", "cancellation", "cancel", "rejected"})


def _classify_event(raw_event: str, taxable_val: Decimal) -> tuple[bool, bool]:
    """Return (is_cancelled_skip, is_return)."""
    words = re.findall(r"[a-z0-9]+", (raw_event or "").lower())
    text = " ".join(words)
    came_back = bool(_RETURN_WORDS & set(words)) or any(p in text for p in _RETURN_PHRASES)
    undone = bool(_UNDONE_WORDS & set(words))
    if undone and not came_back:
        return True, False
    if came_back:
        # "Return cancelled": the buyer kept the goods, so it is a sale.
        return False, not undone
    return False, taxable_val < ZERO


def _report_period(raw_year: str, raw_month: str) -> tuple[int, int] | None:
    """(year, month) of a report that says financial year '2026' or '2026-27' and month '11'."""
    year_match = re.search(r"20[0-9]{2}", raw_year or "")
    month_match = re.fullmatch(r"0?([1-9]|1[0-2])(?:\.0+)?", (raw_month or "").strip())
    if year_match is None or month_match is None:
        return None
    return int(year_match.group(0)), int(month_match.group(1))


def _recognize_sales_header(keys: list[str]) -> dict[str, int] | None:
    cols = _map_headers_best_first(keys, _SALES_ALIASES)
    has_doc = bool(
        cols.get("invoice_number") is not None
        or cols.get("order_id") is not None
        or cols.get("po_number") is not None
    )
    has_date = cols.get("invoice_date") is not None
    has_amount = bool(
        cols.get("taxable_value") is not None or cols.get("invoice_amount") is not None
    )
    if has_doc and has_date and has_amount:
        return cols
    return None


def _recognize_settlement_header(keys: list[str]) -> dict[str, int] | None:
    cols = _map_headers_best_first(keys, _SETTLEMENT_ALIASES)
    has_ref = bool(
        cols.get("utr_or_ref") is not None
        or cols.get("order_or_po_id") is not None
        or cols.get("invoice_number") is not None
    )
    has_payout = cols.get("net_payout") is not None
    if has_ref and has_payout:
        return cols
    return None


def _parse_channel_sales_csv(
    csv_text: str,
    *,
    channel: SalesChannel,
    default_model: ChannelOperatingModel,
    auto_detect_b2b: bool = False,
    seller_state: str = "",
) -> ChannelSalesParseResult:
    """seller_state splits one GST amount into CGST/SGST or IGST when the file has no origin."""
    source = f"{channel.value}_csv"
    label = _CHANNEL_DISPLAY.get(channel, channel.value)
    text = _prepare_csv_text(csv_text)
    if len(text.encode("utf-8")) > MAX_MARKETPLACE_CSV_BYTES:
        raise ValueError(f"{label} CSV exceeds maximum allowed size of 10 MB.")

    _, header_idx, all_rows, keys, cols = _locate_header(text, _recognize_sales_header)
    event_cols = [i for i, key in enumerate(keys) if key in _EVENT_HEADERS] or [
        i for i, key in enumerate(keys) if key in _REASON_HEADERS
    ]
    home_state = _state_from_text_or_gstin(seller_state)

    rows: list[ChannelSalesRow] = []
    order_dates: list[date] = []
    report_months: set[tuple[int, int]] = set()
    unread_value = ZERO
    unread_rows = 0
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []
    sale_rows = 0
    return_rows = 0
    cancelled_skipped = 0
    b2b_count = 0
    b2c_count = 0
    gross_taxable = ZERO
    returns_taxable = ZERO
    net_cgst = ZERO
    net_sgst = ZERO
    net_igst = ZERO
    net_cess = ZERO
    tcs_total = ZERO
    tds_total = ZERO
    short_receipt_total = ZERO
    has_b2b_po_signal = False

    for offset, raw_row in enumerate(all_rows[header_idx + 1 :], start=header_idx + 2):
        if _is_summary_or_separator_row(raw_row):
            continue

        order_id = _cell(raw_row, cols.get("order_id"))
        po_number = _cell(raw_row, cols.get("po_number"))
        invoice_no = _cell(raw_row, cols.get("invoice_number"))
        if not order_id and not po_number and not invoice_no:
            continue

        raw_date = _cell(raw_row, cols.get("invoice_date"))
        try:
            inv_date = parse_ist_date(raw_date)
        except ValueError:
            exceptions.append(
                _hard_exception(
                    source,
                    "INVALID_CHANNEL_INVOICE_DATE",
                    f"{label} row {offset} has unreadable date '{raw_date}'.",
                    metadata={"row_number": offset},
                )
            )
            continue

        raw_cn_date = _cell(raw_row, cols.get("credit_note_date"))
        cn_date: date | None = None
        if raw_cn_date:
            try:
                cn_date = parse_optional_ist_date(raw_cn_date)
            except ValueError:
                warnings.append(f"{label} row {offset}: ignored unreadable credit note date '{raw_cn_date}'.")

        try:
            taxable_raw = _parse_money(_cell(raw_row, cols.get("taxable_value")), field_name="taxable_value", row_number=offset)
            cgst_raw = _parse_money(_cell(raw_row, cols.get("cgst")), field_name="cgst", row_number=offset)
            sgst_raw = _parse_money(_cell(raw_row, cols.get("sgst")), field_name="sgst", row_number=offset)
            igst_raw = _parse_money(_cell(raw_row, cols.get("igst")), field_name="igst", row_number=offset)
            cess_raw = _parse_money(_cell(raw_row, cols.get("cess")), field_name="cess", row_number=offset)
            total_tax_raw = _parse_money(_cell(raw_row, cols.get("total_tax")), field_name="total_tax", row_number=offset)
            inv_amt_raw = _parse_money(_cell(raw_row, cols.get("invoice_amount")), field_name="invoice_amount", row_number=offset)
            gst_rate_raw = _parse_money(_cell(raw_row, cols.get("gst_rate")), field_name="gst_rate", row_number=offset)
            tcs_raw = _parse_money(_cell(raw_row, cols.get("tcs_amount")), field_name="tcs_amount", row_number=offset)
            tds_raw = _parse_money(_cell(raw_row, cols.get("tds_194o")), field_name="tds_194o", row_number=offset)
            short_raw = _parse_money(_cell(raw_row, cols.get("short_receipt")), field_name="short_receipt", row_number=offset)
        except ValueError as exc:
            exceptions.append(
                _hard_exception(source, "INVALID_CHANNEL_AMOUNT", str(exc), metadata={"row_number": offset})
            )
            continue

        event_raw = " | ".join(_cell(raw_row, i) for i in event_cols)
        is_cancelled, is_return = _classify_event(event_raw, taxable_raw)
        # Meesho sends returns as their own file: no status, only the day each one came back.
        raw_return_date = _cell(raw_row, cols.get("return_date"))
        if raw_return_date and not is_cancelled:
            is_return = True
            if cn_date is None:
                try:
                    cn_date = parse_optional_ist_date(raw_return_date)
                except ValueError:
                    cn_date = None
        if is_cancelled:
            cancelled_skipped += 1
            continue

        seller_gstin = _cell(raw_row, cols.get("seller_gstin")).upper()
        buyer_gstin = _cell(raw_row, cols.get("buyer_gstin")).upper()
        ship_from = _state_from_text_or_gstin(_cell(raw_row, cols.get("ship_from_state")), seller_gstin)
        ship_to = _state_from_text_or_gstin(_cell(raw_row, cols.get("ship_to_state")), buyer_gstin)

        taxable_abs = abs(taxable_raw)
        cgst_abs = abs(cgst_raw)
        sgst_abs = abs(sgst_raw)
        igst_abs = abs(igst_raw)
        cess_abs = abs(cess_raw)

        # Meesho / simplified exports sometimes supply Taxable Value + GST Rate % without split columns
        if cgst_abs == ZERO and sgst_abs == ZERO and igst_abs == ZERO:
            derived_tax = abs(total_tax_raw)
            if derived_tax == ZERO and taxable_abs > ZERO and gst_rate_raw > ZERO:
                # Some files write 5% as 0.05.
                rate_pct = gst_rate_raw * HUNDRED if gst_rate_raw < ONE else gst_rate_raw
                derived_tax = _q(taxable_abs * rate_pct / HUNDRED)
            elif derived_tax == ZERO and abs(inv_amt_raw) > taxable_abs and taxable_abs > ZERO:
                derived_tax = _q(abs(inv_amt_raw) - taxable_abs)
            if derived_tax > ZERO:
                sold_from = ship_from or home_state
                if sold_from and ship_to and sold_from == ship_to:
                    half = _q(derived_tax / TWO)
                    cgst_abs = half
                    sgst_abs = half
                else:
                    igst_abs = derived_tax

        if taxable_abs == ZERO and abs(inv_amt_raw) > ZERO:
            taxable_abs = max(ZERO, _q(abs(inv_amt_raw) - cgst_abs - sgst_abs - igst_abs - cess_abs))

        computed_tax = _q(cgst_abs + sgst_abs + igst_abs + cess_abs)
        inv_amt_abs = abs(inv_amt_raw) if abs(inv_amt_raw) > ZERO else _q(taxable_abs + computed_tax)

        # Money billed to the customer that no taxable or GST column explains, often shipping.
        unexplained = _q(inv_amt_abs - taxable_abs - computed_tax)
        if unexplained > ONE:
            unread_value = _q(unread_value + unexplained)
            unread_rows += 1

        buyer_valid = bool(buyer_gstin and validate_gstin(buyer_gstin).valid)
        if buyer_valid or bool(po_number):
            has_b2b_po_signal = True
        row_model = (
            ChannelOperatingModel.B2B_OUTRIGHT_PO
            if (default_model == ChannelOperatingModel.B2B_OUTRIGHT_PO or (auto_detect_b2b and (buyer_valid or bool(po_number))))
            else ChannelOperatingModel.ECO_MARKETPLACE
        )

        sign = Decimal("-1") if is_return else ONE
        if is_return:
            return_rows += 1
            returns_taxable = _q(returns_taxable + taxable_abs)
        else:
            sale_rows += 1
            gross_taxable = _q(gross_taxable + taxable_abs)
        if buyer_valid:
            b2b_count += 1
        else:
            b2c_count += 1

        net_cgst = _q(net_cgst + sign * cgst_abs)
        net_sgst = _q(net_sgst + sign * sgst_abs)
        net_igst = _q(net_igst + sign * igst_abs)
        net_cess = _q(net_cess + sign * cess_abs)
        tcs_total = _q(tcs_total + abs(tcs_raw))
        tds_total = _q(tds_total + abs(tds_raw))
        short_receipt_total = _q(short_receipt_total + abs(short_raw))

        month = _report_period(
            _cell(raw_row, cols.get("report_year")), _cell(raw_row, cols.get("report_month"))
        )
        if month is not None:
            report_months.add(month)
        order_dates.append(inv_date)
        rows.append(
            ChannelSalesRow(
                row_number=offset,
                channel=channel,
                operating_model=row_model,
                seller_gstin=seller_gstin,
                buyer_gstin=buyer_gstin,
                order_id=order_id or po_number or invoice_no,
                po_number=po_number,
                invoice_number=invoice_no or order_id or po_number,
                invoice_date=inv_date,
                is_return=is_return,
                credit_note_no=_cell(raw_row, cols.get("credit_note_no")),
                credit_note_date=cn_date,
                sku=_cell(raw_row, cols.get("sku")),
                hsn_code=_cell(raw_row, cols.get("hsn_code")),
                quantity=_parse_qty(_cell(raw_row, cols.get("quantity"))),
                ship_from_state=ship_from,
                ship_to_state=ship_to,
                taxable_value=taxable_abs,
                cgst=cgst_abs,
                sgst=sgst_abs,
                igst=igst_abs,
                cess=cess_abs,
                total_tax=computed_tax,
                invoice_amount=inv_amt_abs,
                tcs_amount=abs(tcs_raw),
                tds_194o_amount=abs(tds_raw),
                short_receipt_deduction=abs(short_raw),
            )
        )

    if channel == SalesChannel.MEESHO and "sub order num" in keys:
        rows, moved_note = _meesho_report_month(rows, order_dates, report_months)
        if moved_note:
            warnings.append(moved_note)
    if unread_rows:
        noun = "row has" if unread_rows == 1 else "rows have"
        exceptions.append(
            _review_exception(
                source,
                "CHANNEL_INVOICE_TOTAL_NOT_EXPLAINED",
                f"{unread_rows} {label} {noun} a total that is ₹{unread_value} more than the sale "
                "value plus GST. This is often shipping charged to the customer, and GST may be "
                "due on it. Check it with your CA.",
                amount_diff=unread_value,
                metadata={"row_count": unread_rows},
            )
        )

    effective_model = (
        ChannelOperatingModel.B2B_OUTRIGHT_PO
        if (default_model == ChannelOperatingModel.B2B_OUTRIGHT_PO or (auto_detect_b2b and has_b2b_po_signal and b2b_count >= b2c_count))
        else ChannelOperatingModel.ECO_MARKETPLACE
    )
    net_taxable = _q(gross_taxable - returns_taxable)
    net_total_tax = _q(net_cgst + net_sgst + net_igst + net_cess)
    return ChannelSalesParseResult(
        safe_end_state=_safe_end_state(exceptions),
        channel=channel,
        operating_model=effective_model,
        rows=tuple(rows),
        sale_rows=sale_rows,
        return_rows=return_rows,
        cancelled_rows_skipped=cancelled_skipped,
        b2b_row_count=b2b_count,
        b2c_row_count=b2c_count,
        gross_taxable_value=gross_taxable,
        returns_taxable_value=returns_taxable,
        net_taxable_value=net_taxable,
        net_cgst=net_cgst,
        net_sgst=net_sgst,
        net_igst=net_igst,
        net_cess=net_cess,
        net_total_tax=net_total_tax,
        tcs_total=tcs_total,
        tds_194o_total=tds_total,
        short_receipt_total=short_receipt_total,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
    )


def _meesho_report_month(
    rows: list[ChannelSalesRow],
    order_dates: list[date],
    report_months: set[tuple[int, int]],
) -> tuple[list[ChannelSalesRow], str]:
    """Count every sale of Meesho's GST report in the month of the report.

    The report lists orders by the day they were delivered. An order placed on 29 November and
    delivered in December is in December's report, and in the TCS Meesho files for December.
    """
    if not order_dates:
        return rows, ""
    newest = max(order_dates)
    if len(report_months) == 1:
        year, month = next(iter(report_months))
        # A financial year column says 2026 for January to March 2027 too.
        if month <= 3 and newest.year == year + 1:
            year += 1
    elif not report_months and (newest - min(order_dates)).days <= 62:
        year, month = newest.year, newest.month
    else:
        return rows, ""
    first = date(year, month, 1)
    moved = 0
    out: list[ChannelSalesRow] = []
    for row in rows:
        if not row.is_return and row.invoice_date < first:
            moved += 1
            row = row.model_copy(update={"invoice_date": first})
        out.append(row)
    if not moved:
        return rows, ""
    noun = "order placed" if moved == 1 else "orders placed"
    verb = "is" if moved == 1 else "are"
    return out, (
        f"{moved} Meesho {noun} in an earlier month {verb} counted in "
        f"{first.strftime('%B %Y')}, the month Meesho reported."
    )


def _parse_channel_settlement_csv(
    csv_text: str,
    *,
    channel: SalesChannel,
) -> ChannelSettlementParseResult:
    source = f"{channel.value}_settlement_csv"
    label = _CHANNEL_DISPLAY.get(channel, channel.value)
    text = _prepare_csv_text(csv_text)
    _, header_idx, all_rows, _keys, cols = _locate_header(text, _recognize_settlement_header)

    rows: list[ChannelSettlementRow] = []
    exceptions: list[ReconciliationException] = []
    warnings: list[str] = []
    tot_gross = ZERO
    tot_fee = ZERO
    tot_fee_gst = ZERO
    tot_tcs = ZERO
    tot_tds = ZERO
    tot_short = ZERO
    tot_net = ZERO

    for offset, raw_row in enumerate(all_rows[header_idx + 1 :], start=header_idx + 2):
        if _is_summary_or_separator_row(raw_row):
            continue
        utr = _cell(raw_row, cols.get("utr_or_ref"))
        ref_id = _cell(raw_row, cols.get("order_or_po_id"))
        inv_no = _cell(raw_row, cols.get("invoice_number"))
        if not utr and not ref_id and not inv_no:
            continue

        raw_pay_dt = _cell(raw_row, cols.get("payment_date"))
        pay_dt: date | None = None
        if raw_pay_dt:
            try:
                pay_dt = parse_optional_ist_date(raw_pay_dt)
            except ValueError:
                warnings.append(f"{label} payout row {offset}: unreadable date '{raw_pay_dt}'.")

        try:
            gross = _parse_money(_cell(raw_row, cols.get("gross_amount")), field_name="gross_amount", row_number=offset)
            fee = abs(_parse_money(_cell(raw_row, cols.get("commission_fee")), field_name="commission_fee", row_number=offset))
            fee_gst = abs(_parse_money(_cell(raw_row, cols.get("commission_gst")), field_name="commission_gst", row_number=offset))
            tcs = abs(_parse_money(_cell(raw_row, cols.get("tcs_deducted")), field_name="tcs_deducted", row_number=offset))
            tds = abs(_parse_money(_cell(raw_row, cols.get("tds_deducted")), field_name="tds_deducted", row_number=offset))
            short = abs(_parse_money(_cell(raw_row, cols.get("short_receipt")), field_name="short_receipt", row_number=offset))
            net_pay = _parse_money(_cell(raw_row, cols.get("net_payout")), field_name="net_payout", row_number=offset)
        except ValueError as exc:
            exceptions.append(
                _hard_exception(source, "INVALID_SETTLEMENT_AMOUNT", str(exc), metadata={"row_number": offset})
            )
            continue

        tot_gross = _q(tot_gross + gross)
        tot_fee = _q(tot_fee + fee)
        tot_fee_gst = _q(tot_fee_gst + fee_gst)
        tot_tcs = _q(tot_tcs + tcs)
        tot_tds = _q(tot_tds + tds)
        tot_short = _q(tot_short + short)
        tot_net = _q(tot_net + net_pay)

        rows.append(
            ChannelSettlementRow(
                row_number=offset,
                channel=channel,
                utr_or_ref=utr,
                payment_date=pay_dt,
                order_or_po_id=ref_id,
                invoice_number=inv_no,
                gross_amount=gross,
                commission_fee=fee,
                commission_gst=fee_gst,
                tcs_deducted=tcs,
                tds_deducted=tds,
                short_receipt_deduction=short,
                net_payout_amount=net_pay,
            )
        )

    if not rows and not exceptions:
        exceptions.append(
            _review_exception(source, "EMPTY_SETTLEMENT_FILE", f"No payout rows found in {label} settlement file.")
        )

    return ChannelSettlementParseResult(
        safe_end_state=_safe_end_state(exceptions),
        channel=channel,
        rows=tuple(rows),
        total_gross_amount=tot_gross,
        total_commission_fee=tot_fee,
        total_commission_gst=tot_fee_gst,
        total_tcs=tot_tcs,
        total_tds=tot_tds,
        total_short_receipt=tot_short,
        total_bank_settlement=tot_net,
        warnings=tuple(warnings),
        exceptions=tuple(exceptions),
    )


def _build_channel_multichannel_lines(
    sales: ChannelSalesParseResult,
    settlement: ChannelSettlementParseResult | None = None,
    *,
    default_dispatch_state: str = "",
) -> tuple[list[MultiChannelOrderLine], list[ReconciliationException]]:
    """Aggregate parsed channel sales + optional settlement into MultiChannelOrderLine records."""
    exceptions: list[ReconciliationException] = []
    if not sales.rows:
        return [], exceptions

    fallback_dispatch = normalize_state_code(default_dispatch_state) if default_dispatch_state.strip() else "MH"
    if fallback_dispatch not in VALID_STATE_CODES:
        fallback_dispatch = "MH"

    groups: dict[tuple[str, str, str, ChannelOperatingModel], dict[str, Any]] = {}
    for row in sales.rows:
        dispatch = row.ship_from_state or fallback_dispatch
        buyer = row.ship_to_state or dispatch
        buyer_gstin = row.buyer_gstin
        key = (dispatch, buyer, buyer_gstin, row.operating_model)
        bucket = groups.setdefault(
            key,
            {
                "gross": ZERO,
                "returns": ZERO,
                "gst": ZERO,
                "tcs": ZERO,
                "tds": ZERO,
                "short": ZERO,
                "refs": [],
            },
        )
        if row.is_return:
            bucket["returns"] = _q(bucket["returns"] + row.taxable_value)
            bucket["gst"] = _q(bucket["gst"] - row.total_tax)
        else:
            bucket["gross"] = _q(bucket["gross"] + row.taxable_value)
            bucket["gst"] = _q(bucket["gst"] + row.total_tax)
        bucket["tcs"] = _q(bucket["tcs"] + row.tcs_amount)
        bucket["tds"] = _q(bucket["tds"] + row.tds_194o_amount)
        bucket["short"] = _q(bucket["short"] + row.short_receipt_deduction)
        if row.invoice_number and len(bucket["refs"]) < 3:
            bucket["refs"].append(row.invoice_number)

    # Distribute settlement totals proportionally by net sales across grouped state buckets
    total_net_sales = sum(
        (max(ZERO, _q(b["gross"] - b["returns"])) for b in groups.values()), ZERO
    )
    settle_fee = settlement.total_commission_fee if settlement else ZERO
    settle_fee_gst = settlement.total_commission_gst if settlement else ZERO
    settle_tcs = settlement.total_tcs if settlement else ZERO
    settle_tds = settlement.total_tds if settlement else ZERO
    settle_short = settlement.total_short_receipt if settlement else ZERO
    settle_net = settlement.total_bank_settlement if settlement else ZERO

    ordered_keys = sorted(groups.keys())
    lines: list[MultiChannelOrderLine] = []
    rem_fee, rem_fee_gst, rem_tcs, rem_tds, rem_short, rem_net = (
        settle_fee, settle_fee_gst, settle_tcs, settle_tds, settle_short, settle_net
    )

    for idx, key in enumerate(ordered_keys, start=1):
        dispatch, buyer, buyer_gstin, model = key
        b = groups[key]
        net_val = max(ZERO, _q(b["gross"] - b["returns"]))
        is_last = idx == len(ordered_keys)

        def share(
            total: Decimal,
            remaining: Decimal,
            *,
            _last: bool = is_last,
            _net: Decimal = net_val,
        ) -> Decimal:
            if _last:
                return remaining
            if total_net_sales <= ZERO:
                return ZERO
            return _q(total * _net / total_net_sales)

        line_fee = share(settle_fee, rem_fee)
        line_fee_gst = share(settle_fee_gst, rem_fee_gst)
        line_tcs = share(settle_tcs, rem_tcs) if settlement and settle_tcs > ZERO else b["tcs"]
        line_tds = share(settle_tds, rem_tds) if settlement and settle_tds > ZERO else b["tds"]
        line_short = share(settle_short, rem_short) if settlement and settle_short > ZERO else b["short"]
        line_net = (
            share(settle_net, rem_net)
            if settlement
            else max(ZERO, _q(net_val + b["gst"] - line_tcs - line_tds - line_short))
        )
        rem_fee = _q(rem_fee - line_fee)
        rem_fee_gst = _q(rem_fee_gst - line_fee_gst)
        rem_tcs = _q(rem_tcs - (share(settle_tcs, rem_tcs) if settlement else ZERO))
        rem_tds = _q(rem_tds - (share(settle_tds, rem_tds) if settlement else ZERO))
        rem_short = _q(rem_short - (share(settle_short, rem_short) if settlement else ZERO))
        rem_net = _q(rem_net - (share(settle_net, rem_net) if settlement else ZERO))

        prefix = sales.channel.value.upper()[:6]
        lines.append(
            MultiChannelOrderLine(
                line_id=f"{prefix}-{dispatch}-{buyer}-{idx:02d}",
                channel=sales.channel,
                operating_model=model,
                dispatch_warehouse_state=dispatch,
                buyer_state=buyer,
                buyer_gstin=buyer_gstin,
                gross_taxable_value=b["gross"],
                returns_taxable_value=b["returns"],
                net_gst_amount=max(ZERO, b["gst"]),
                commission_fee=line_fee,
                commission_gst=line_fee_gst,
                reported_tcs_deducted=line_tcs,
                reported_tds_194o_deducted=line_tds,
                po_short_receipt_deduction=line_short,
                net_payout_received=line_net,
                reference=", ".join(b["refs"]),
            )
        )

    return lines, exceptions


# ---------------------------------------------------------------------------
# Public channel entrypoints (Blinkit, Zepto, Meesho, Nykaa)
# ---------------------------------------------------------------------------


def parse_blinkit_sales_csv(csv_text: str, *, seller_state: str = "") -> ChannelSalesParseResult:
    return _parse_channel_sales_csv(
        csv_text,
        seller_state=seller_state,
        channel=SalesChannel.BLINKIT_B2B_PO,
        default_model=ChannelOperatingModel.B2B_OUTRIGHT_PO,
    )


def parse_blinkit_settlement_csv(csv_text: str) -> ChannelSettlementParseResult:
    return _parse_channel_settlement_csv(csv_text, channel=SalesChannel.BLINKIT_B2B_PO)


def build_blinkit_multichannel_lines(
    sales: ChannelSalesParseResult,
    settlement: ChannelSettlementParseResult | None = None,
    *,
    default_dispatch_state: str = "",
) -> tuple[list[MultiChannelOrderLine], list[ReconciliationException]]:
    return _build_channel_multichannel_lines(
        sales, settlement, default_dispatch_state=default_dispatch_state
    )


def parse_zepto_sales_csv(csv_text: str, *, seller_state: str = "") -> ChannelSalesParseResult:
    return _parse_channel_sales_csv(
        csv_text,
        seller_state=seller_state,
        channel=SalesChannel.ZEPTO_B2B_PO,
        default_model=ChannelOperatingModel.B2B_OUTRIGHT_PO,
    )


def parse_zepto_settlement_csv(csv_text: str) -> ChannelSettlementParseResult:
    return _parse_channel_settlement_csv(csv_text, channel=SalesChannel.ZEPTO_B2B_PO)


def build_zepto_multichannel_lines(
    sales: ChannelSalesParseResult,
    settlement: ChannelSettlementParseResult | None = None,
    *,
    default_dispatch_state: str = "",
) -> tuple[list[MultiChannelOrderLine], list[ReconciliationException]]:
    return _build_channel_multichannel_lines(
        sales, settlement, default_dispatch_state=default_dispatch_state
    )


def parse_meesho_sales_csv(csv_text: str, *, seller_state: str = "") -> ChannelSalesParseResult:
    return _parse_channel_sales_csv(
        csv_text,
        seller_state=seller_state,
        channel=SalesChannel.MEESHO,
        default_model=ChannelOperatingModel.ECO_MARKETPLACE,
    )


def parse_meesho_settlement_csv(csv_text: str) -> ChannelSettlementParseResult:
    return _parse_channel_settlement_csv(csv_text, channel=SalesChannel.MEESHO)


def build_meesho_multichannel_lines(
    sales: ChannelSalesParseResult,
    settlement: ChannelSettlementParseResult | None = None,
    *,
    default_dispatch_state: str = "",
) -> tuple[list[MultiChannelOrderLine], list[ReconciliationException]]:
    return _build_channel_multichannel_lines(
        sales, settlement, default_dispatch_state=default_dispatch_state
    )


def parse_nykaa_sales_csv(csv_text: str, *, seller_state: str = "") -> ChannelSalesParseResult:
    return _parse_channel_sales_csv(
        csv_text,
        seller_state=seller_state,
        channel=SalesChannel.NYKAA,
        default_model=ChannelOperatingModel.ECO_MARKETPLACE,
        auto_detect_b2b=True,
    )


def parse_nykaa_settlement_csv(csv_text: str) -> ChannelSettlementParseResult:
    return _parse_channel_settlement_csv(csv_text, channel=SalesChannel.NYKAA)


def build_nykaa_multichannel_lines(
    sales: ChannelSalesParseResult,
    settlement: ChannelSettlementParseResult | None = None,
    *,
    default_dispatch_state: str = "",
) -> tuple[list[MultiChannelOrderLine], list[ReconciliationException]]:
    return _build_channel_multichannel_lines(
        sales, settlement, default_dispatch_state=default_dispatch_state
    )


# Silence unused imports kept for parity if callers inspect helpers
_ = (defaultdict, normalize_order_id)
