"""Deterministic marketplace tax-report rows -> GSTR-1 outward supply lines (exact Decimal only)."""

from __future__ import annotations

from calendar import monthrange
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
import re
from typing import Any

from src.engine.gst import (
    B2CL_INVOICE_THRESHOLD_INR,
    _is_safe_decimal,
    GST_RATE_SLABS_PCT,
    GST_STATE_PREFIX_MAP,
    validate_gstin,
)
from src.engine.reconcile_sales import sanitize_gst_invoice_number
from src.ingest.shopify_csv import normalize_order_id, normalize_state_code
from src.schema import (
    MAX_SAFE_MONEY,
    AmazonMTRRow,
    AmazonSettlementParseResult,
    ChannelSalesRow,
    ChannelSettlementParseResult,
    FlipkartSalesRow,
    FlipkartSettlementParseResult,
    GSPOutwardSupplyLine,
    MarketplacePayout,
    ReconciliationException,
    SafeEndState,
    TriageBucket,
)

ZERO = Decimal("0.00")
PAISE = Decimal("0.01")
HUNDRED = Decimal("100")
RATE_TOLERANCE = Decimal("0.05")
PER_PIECE_TOLERANCE = Decimal("0.01")
MIXED_HEAD_TOLERANCE = Decimal("0.01")
MAX_PROBLEMS_PER_KIND_PER_MONTH = 10


_STATE_TO_GST_PREFIX: dict[str, str] = {
    code: prefix for prefix, (code, _name) in GST_STATE_PREFIX_MAP.items()
}
_LEGAL_DOC_RE = re.compile(r"^[A-Za-z0-9/-]{1,16}$")


@dataclass(frozen=True)
class MarketplaceSaleRow:
    row_number: int
    seller_gstin: str
    invoice_number: str
    invoice_date: date
    is_return: bool
    credit_note_no: str
    credit_note_date: date | None
    order_id: str
    hsn_code: str
    quantity: Decimal
    ship_from_state: str
    ship_to_state: str
    buyer_gstin: str
    taxable_value: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal
    cess: Decimal


@dataclass(frozen=True)
class MarketplaceGstSales:
    lines_by_period: dict[str, tuple[GSPOutwardSupplyLine, ...]]
    problems_by_period: dict[str, tuple[ReconciliationException, ...]]
    invoices_total: dict[str, int]
    invoices_included: dict[str, int]


def _q(amount: Decimal) -> Decimal:
    return amount.quantize(PAISE, rounding=ROUND_HALF_UP)


def _fmt_money(amount: Decimal) -> str:
    return format(_q(amount), "f")


def _period_of(dt: date) -> str:
    return f"{dt.month:02d}{dt.year:04d}"


def _period_sort_key(period: str) -> tuple[int, int]:
    if len(period) == 6 and period.isdigit():
        return (int(period[2:]), int(period[:2]))
    return (0, 0)


def legal_document_number(raw: str) -> str:
    text = (raw or "").strip()
    if text and _LEGAL_DOC_RE.fullmatch(text):
        return text
    return sanitize_gst_invoice_number(text)


def _last_day_of_period(period: str) -> date:
    if len(period) == 6 and period.isdigit():
        month = int(period[:2])
        year = int(period[2:])
        if 1 <= month <= 12 and 1 <= year <= 9999:
            return date(year, month, monthrange(year, month)[1])
    return date(1970, 1, 1)


def _state_code(raw: str) -> str:
    cleaned = (raw or "").replace("\u00a0", " ").strip().upper()
    if not cleaned:
        return ""
    if cleaned in GST_STATE_PREFIX_MAP:
        return GST_STATE_PREFIX_MAP[cleaned][0]
    normalized = normalize_state_code(cleaned)
    if normalized in _STATE_TO_GST_PREFIX:
        return normalized
    if normalized in GST_STATE_PREFIX_MAP:
        return GST_STATE_PREFIX_MAP[normalized][0]
    return ""


def _is_return_row(row: MarketplaceSaleRow) -> bool:
    return bool(row.is_return)


def _one_order_id(rows: Sequence[MarketplaceSaleRow]) -> str:
    """The order number the rows share, or "" when they belong to several orders."""
    orders = {row.order_id.strip().upper() for row in rows if row.order_id.strip()}
    return next(iter(orders)) if len(orders) == 1 else ""


RETURN_LINE_KINDS = frozenset(
    {"cdnr_credit_note", "cdnur_credit_note", "nil_rated_return"}
)


def _is_return_line(line: GSPOutwardSupplyLine) -> bool:
    return line.supply_kind.strip().lower() in RETURN_LINE_KINDS


def _numbered_by_order(line: GSPOutwardSupplyLine) -> bool:
    """True when the file had no invoice number, so the order number stands in for it."""
    if not line.order_id:
        return False
    order_number = legal_document_number(line.order_id)
    return line.doc_no.strip().upper() in {
        order_number.upper(),
        legal_document_number(f"CN-{order_number}").upper(),
    }


def _line_total(line: GSPOutwardSupplyLine) -> Decimal:
    return line.taxable_value + line.cgst + line.sgst + line.igst + line.cess


def count_each_order_once(
    lines: Sequence[GSPOutwardSupplyLine], *, channel_label: str, period: str
) -> tuple[list[GSPOutwardSupplyLine], list[ReconciliationException]]:
    """Leave out a sale or return that another file already gives with its invoice number.

    Meesho puts returns in a file of their own that has only the order number. The same return
    can be in the main report with an invoice number. Two entries with real numbers are two
    documents and both stay. When the two files give different amounts, the numbered one counts
    and the founder is asked.
    """
    numbered: dict[tuple[bool, str], Decimal] = {}
    by_order: dict[tuple[bool, str], list[GSPOutwardSupplyLine]] = {}
    for line in lines:
        key = (_is_return_line(line), line.order_id)
        if not line.order_id:
            continue
        if _numbered_by_order(line):
            by_order.setdefault(key, []).append(line)
        else:
            numbered[key] = numbered.get(key, ZERO) + _line_total(line)

    repeated = {key for key in by_order if key in numbered}
    kept = [
        line
        for line in lines
        if not (
            (_is_return_line(line), line.order_id) in repeated and _numbered_by_order(line)
        )
    ]
    problems: list[ReconciliationException] = []
    for key in sorted(repeated):
        is_return, order_id = key
        other = sum((_line_total(line) for line in by_order[key]), ZERO)
        gap = abs(other - numbered[key])
        if gap <= RATE_TOLERANCE:
            continue
        what = "return" if is_return else "sale"
        doc_no = by_order[key][0].doc_no
        problems.append(
            _review_problem(
                code="MARKETPLACE_FILES_DISAGREE",
                narration=(
                    f"Two {channel_label} files give a different amount for the {what} of order "
                    f"{order_id}: Rs {_fmt_money(numbered[key])} and Rs {_fmt_money(other)}. "
                    f"Lemon counted Rs {_fmt_money(numbered[key])}, once. Check which one is right."
                ),
                amount=gap,
                metadata={
                    "period": period,
                    "doc_key": doc_no.strip().upper(),
                    "invoice_number": doc_no,
                    "is_return": is_return,
                    "left_out": True,
                },
            )
        )
    return kept, problems


def main_month_for_rows(rows: Sequence[MarketplaceSaleRow]) -> str:
    """Return the file's main month (most sale rows, latest on a tie)."""
    sale_counts: dict[str, int] = {}
    latest_invoice_period = ""
    for row in rows:
        period = _period_of(row.invoice_date)
        if (
            latest_invoice_period == ""
            or _period_sort_key(period) > _period_sort_key(latest_invoice_period)
        ):
            latest_invoice_period = period
        if not _is_return_row(row):
            sale_counts[period] = sale_counts.get(period, 0) + 1
    if sale_counts:
        return max(
            sale_counts,
            key=lambda p: (sale_counts[p], _period_sort_key(p)),
        )
    return latest_invoice_period


def _flipkart_is_return(row: FlipkartSalesRow) -> bool:
    event_text = re.sub(r"[\s_\-]+", " ", (row.event_type or "").strip().lower()).strip()
    sub_text = re.sub(
        r"[\s_\-]+", " ", (row.event_sub_type or "").strip().lower()
    ).strip()
    combined = f"{event_text} {sub_text}".strip()
    event_return = False
    if event_text == "sale" or ("return" in combined and "cancel" in combined):
        event_return = False
    elif "cancel" in combined:
        event_return = True
    elif (
        "return" in combined
        or re.search(r"\brto\b", combined) is not None
        or "customer return" in combined
        or "courier return" in combined
    ):
        event_return = True
    elif event_text in {"", "order"} or "sale" in combined:
        event_return = False
    sign_return = (
        row.taxable_value < ZERO
        or row.cgst < ZERO
        or row.sgst < ZERO
        or row.igst < ZERO
        or row.cess < ZERO
    )
    return event_return or sign_return


def rows_from_amazon(rows: Sequence[AmazonMTRRow]) -> list[MarketplaceSaleRow]:
    converted: list[MarketplaceSaleRow] = []
    for row in rows:
        txn = (row.transaction_type or "").strip().lower()
        converted.append(
            MarketplaceSaleRow(
                row_number=row.row_number,
                seller_gstin=(row.seller_gstin or "").strip().upper(),
                invoice_number=(row.invoice_number or "").strip(),
                invoice_date=row.invoice_date,
                is_return=txn not in {"", "shipment", "sale"},
                credit_note_no=(row.credit_note_no or "").strip(),
                credit_note_date=row.credit_note_date,
                order_id=(row.order_id or "").strip(),
                hsn_code=(row.hsn_code or "").strip(),
                quantity=abs(row.quantity),
                ship_from_state=(row.ship_from_state or "").strip(),
                ship_to_state=(row.ship_to_state or "").strip(),
                buyer_gstin=(row.buyer_gstin or "").strip().upper(),
                taxable_value=abs(row.taxable_value),
                cgst=abs(row.cgst),
                sgst=abs(row.sgst),
                igst=abs(row.igst),
                cess=abs(row.cess),
            )
        )
    return converted


def rows_from_flipkart(rows: Sequence[FlipkartSalesRow]) -> list[MarketplaceSaleRow]:
    row_meta: list[tuple[FlipkartSalesRow, bool, str, str]] = []
    sale_invoice_numbers: set[str] = set()
    sale_invoice_by_order: dict[str, str] = {}
    for row in rows:
        is_return = _flipkart_is_return(row)
        raw_number = (row.invoice_number or "").strip()
        raw_order = (row.order_id or "").strip()
        row_meta.append((row, is_return, raw_number, raw_order))
        if not is_return and raw_number:
            sale_invoice_numbers.add(raw_number.upper())
            order_key = normalize_order_id(raw_order)
            if order_key and order_key not in sale_invoice_by_order:
                sale_invoice_by_order[order_key] = raw_number

    converted: list[MarketplaceSaleRow] = []
    for row, is_return, raw_number, raw_order in row_meta:
        if is_return:
            carries_sale_number = bool(
                raw_number and raw_number.upper() in sale_invoice_numbers
            )
            credit_note_no = (
                "" if (not raw_number or carries_sale_number) else raw_number
            )
            if carries_sale_number:
                original_invoice = raw_number
            else:
                order_key = normalize_order_id(raw_order)
                original_invoice = (
                    sale_invoice_by_order.get(order_key, "") or raw_order
                )
        else:
            credit_note_no = ""
            original_invoice = raw_number
        converted.append(
            MarketplaceSaleRow(
                row_number=row.row_number,
                seller_gstin=(row.seller_gstin or "").strip().upper(),
                invoice_number=original_invoice,
                invoice_date=row.invoice_date,
                is_return=is_return,
                credit_note_no=credit_note_no,
                credit_note_date=row.credit_note_date,
                order_id=raw_order,
                hsn_code=(row.hsn_code or "").strip(),
                quantity=abs(row.quantity),
                ship_from_state=(row.ship_from_state or "").strip(),
                ship_to_state=(row.delivery_state or "").strip(),
                buyer_gstin=(row.buyer_gstin or "").strip().upper(),
                taxable_value=abs(row.taxable_value),
                cgst=abs(row.cgst),
                sgst=abs(row.sgst),
                igst=abs(row.igst),
                cess=abs(row.cess),
            )
        )
    return converted


def rows_from_channel_sales(
    rows: Sequence[ChannelSalesRow],
) -> list[MarketplaceSaleRow]:
    """Convert Blinkit, Zepto, Meesho, or Nykaa rows into GSTR-1 MarketplaceSaleRow items."""
    converted: list[MarketplaceSaleRow] = []
    for row in rows:
        converted.append(
            MarketplaceSaleRow(
                row_number=row.row_number,
                seller_gstin=(row.seller_gstin or "").strip().upper(),
                invoice_number=(row.invoice_number or "").strip(),
                invoice_date=row.invoice_date,
                is_return=bool(row.is_return),
                credit_note_no=(row.credit_note_no or "").strip(),
                credit_note_date=row.credit_note_date,
                order_id=(row.order_id or row.po_number or "").strip(),
                hsn_code=(row.hsn_code or "").strip(),
                quantity=abs(row.quantity),
                ship_from_state=(row.ship_from_state or "").strip(),
                ship_to_state=(row.ship_to_state or "").strip(),
                buyer_gstin=(row.buyer_gstin or "").strip().upper(),
                taxable_value=abs(row.taxable_value),
                cgst=abs(row.cgst),
                sgst=abs(row.sgst),
                igst=abs(row.igst),
                cess=abs(row.cess),
            )
        )
    return converted


def _review_problem(
    *,
    code: str,
    narration: str,
    amount: Decimal,
    metadata: dict[str, Any],
) -> ReconciliationException:
    return ReconciliationException(
        source="marketplace_sales",
        code=code,
        severity=SafeEndState.NEEDS_REVIEW,
        bucket=TriageBucket.C,
        amount_diff=_q(amount),
        narration=narration,
        metadata=metadata,
    )


def _match_gst_rate(
    taxable: Decimal, tax_total: Decimal, quantity: Decimal
) -> Decimal | None:
    tolerance = max(RATE_TOLERANCE, PER_PIECE_TOLERANCE * abs(quantity))
    best_slab: Decimal | None = None
    best_diff: Decimal | None = None
    for slab in sorted(GST_RATE_SLABS_PCT):
        expected_tax = taxable * slab / HUNDRED
        diff = abs(expected_tax - tax_total)
        if best_diff is None or diff < best_diff:
            best_diff = diff
            best_slab = slab
    if best_slab is not None and best_diff is not None and best_diff <= tolerance:
        return best_slab
    return None


@dataclass(frozen=True)
class _DocRow:
    row: MarketplaceSaleRow
    period: str
    doc_no: str
    doc_key: str
    orig_doc_no: str
    is_return: bool
    doc_date: date


@dataclass(frozen=True)
class _EvalRow:
    doc: _DocRow
    rate: Decimal
    place_of_supply: str
    supply_kind: str
    recipient_gstin: str
    buyer_valid: bool


def _evaluate_row(
    doc: _DocRow,
    *,
    channel_label: str,
    brand_gstin: str,
    brand_state: str,
) -> tuple[_EvalRow | None, ReconciliationException | None]:
    row = doc.row
    taxable = abs(row.taxable_value)
    cgst = abs(row.cgst)
    sgst = abs(row.sgst)
    igst = abs(row.igst)
    total_tax = cgst + sgst + igst
    display = doc.doc_no or doc.row.invoice_number or "(no invoice number)"
    base_metadata: dict[str, Any] = {
        "period": doc.period,
        "doc_key": doc.doc_key,
        "invoice_number": display,
        "row_number": row.row_number,
        "is_return": bool(doc.is_return),
        "left_out": True,
    }

    if (cgst > ZERO or sgst > ZERO) and igst > ZERO:
        return None, _review_problem(
            code="MARKETPLACE_RATE_UNCLEAR",
            narration=(
                f"{channel_label} invoice {display} has mixed GST heads, "
                "so it is not in the return yet."
            ),
            amount=taxable,
            metadata={**base_metadata, "reason": "mixed_gst_heads"},
        )
    if abs(cgst - sgst) > MIXED_HEAD_TOLERANCE:
        return None, _review_problem(
            code="MARKETPLACE_RATE_UNCLEAR",
            narration=(
                f"{channel_label} invoice {display} has mixed GST heads, "
                "so it is not in the return yet."
            ),
            amount=taxable,
            metadata={**base_metadata, "reason": "mixed_gst_heads"},
        )

    rate = _match_gst_rate(taxable, total_tax, row.quantity)
    if rate is None:
        return None, _review_problem(
            code="MARKETPLACE_RATE_UNCLEAR",
            narration=(
                f"{channel_label} invoice {display} has Rs {_fmt_money(total_tax)} GST "
                f"on Rs {_fmt_money(taxable)}. No GST rate matches that, "
                "so it is not in the return yet."
            ),
            amount=taxable,
            metadata={
                **base_metadata,
                "gst_amount": _fmt_money(total_tax),
                "taxable_value": _fmt_money(taxable),
            },
        )

    buyer = (row.buyer_gstin or "").strip().upper()
    buyer_check = validate_gstin(buyer) if buyer else None
    buyer_valid = bool(buyer_check is not None and buyer_check.valid)

    seller_state_code = _state_code(brand_state)
    seller_prefix = brand_gstin.strip().upper()[:2] if brand_gstin.strip() else ""
    if seller_prefix not in GST_STATE_PREFIX_MAP:
        seller_prefix = _STATE_TO_GST_PREFIX.get(seller_state_code, "")
    if not seller_state_code and seller_prefix in GST_STATE_PREFIX_MAP:
        seller_state_code = GST_STATE_PREFIX_MAP[seller_prefix][0]

    place_prefix = ""
    if buyer_valid:
        buyer_state_code = buyer_check.state_code if buyer_check is not None else ""
        buyer_prefix = buyer[:2]
        if buyer_prefix in GST_STATE_PREFIX_MAP:
            same_state = (
                bool(seller_state_code and buyer_state_code == seller_state_code)
                or bool(seller_prefix and buyer_prefix == seller_prefix)
            )
            if same_state:
                heads_agree = igst == ZERO
            else:
                heads_agree = cgst == ZERO and sgst == ZERO
            if heads_agree:
                place_prefix = buyer_prefix

    if not place_prefix:
        delivery_code = _state_code(row.ship_to_state)
        place_prefix = _STATE_TO_GST_PREFIX.get(delivery_code, "")
        if not place_prefix:
            raw_state = (row.ship_to_state or "").strip()
            state_note = f"'{raw_state}'" if raw_state else "a blank state"
            return None, _review_problem(
                code="MARKETPLACE_STATE_MISSING",
                narration=(
                    f"{channel_label} invoice {display} has an unknown delivery state "
                    f"({state_note}), so it is not in the return yet."
                ),
                amount=taxable,
                metadata={**base_metadata, "ship_to_state": raw_state},
            )

    if not place_prefix or place_prefix not in GST_STATE_PREFIX_MAP:
        return None, _review_problem(
            code="MARKETPLACE_STATE_MISSING",
            narration=(
                f"{channel_label} invoice {display} has an unknown delivery state, "
                "so it is not in the return yet."
            ),
            amount=taxable,
            metadata=base_metadata,
        )

    if row.is_return:
        if rate == ZERO:
            kind = "nil_rated_return"
        else:
            kind = "cdnr_credit_note"
    else:
        if rate == ZERO:
            kind = "nil_rated"
        else:
            kind = "b2b" if buyer_valid else "b2c"

    recipient = buyer if buyer_valid and kind != "b2c" else ""
    return (
        _EvalRow(
            doc=doc,
            rate=rate,
            place_of_supply=place_prefix,
            supply_kind=kind,
            recipient_gstin=recipient,
            buyer_valid=buyer_valid,
        ),
        None,
    )


def cap_marketplace_problems(
    problems: Sequence[ReconciliationException],
    *,
    period: str,
    channel_label: str,
) -> tuple[ReconciliationException, ...]:
    if not problems:
        return ()
    grouped: dict[str, list[ReconciliationException]] = {}
    code_order: list[str] = []
    for problem in problems:
        if problem.code not in grouped:
            grouped[problem.code] = []
            code_order.append(problem.code)
        grouped[problem.code].append(problem)
    capped: list[ReconciliationException] = []
    for code in code_order:
        items = grouped[code]
        if len(items) <= MAX_PROBLEMS_PER_KIND_PER_MONTH:
            capped.extend(items)
            continue
        capped.extend(items[:MAX_PROBLEMS_PER_KIND_PER_MONTH])
        extra_items = items[MAX_PROBLEMS_PER_KIND_PER_MONTH:]
        extra_count = len(extra_items)
        extra_amount = sum((item.amount_diff for item in extra_items), ZERO)
        left_out = code != "MARKETPLACE_BUYER_GSTIN_INVALID"
        if code == "MARKETPLACE_RATE_UNCLEAR":
            narration = (
                f"{extra_count} more {channel_label} invoices have an unclear GST rate "
                "and are not in the return yet."
            )
        elif code == "MARKETPLACE_STATE_MISSING":
            narration = (
                f"{extra_count} more {channel_label} invoices have an unknown delivery state "
                "and are not in the return yet."
            )
        elif code == "MARKETPLACE_OTHER_GSTIN":
            narration = f"{extra_count} more GST numbers were left out of this return."
        elif code == "MARKETPLACE_BUYER_GSTIN_INVALID":
            narration = (
                f"{extra_count} more {channel_label} invoices have a customer GST number that "
                "is not valid. They count as sales without a GST number."
            )
        else:
            narration = (
                f"{extra_count} more {channel_label} invoices need a look and are not in the "
                "return yet."
            )
        capped.append(
            _review_problem(
                code=code,
                narration=narration,
                amount=extra_amount,
                metadata={
                    "period": period,
                    "more_count": extra_count,
                    "kind": code,
                    "summary": True,
                    "left_out": left_out,
                },
            )
        )
    return tuple(capped)


def build_marketplace_gst_sales(
    rows: Sequence[MarketplaceSaleRow],
    *,
    channel_label: str,
    brand_gstin: str,
    brand_state: str,
) -> MarketplaceGstSales:
    """Build GSTR-1 outward supply lines per MMYYYY month from parsed marketplace rows."""
    label = channel_label.strip() or "Marketplace"
    brand = (brand_gstin or "").strip().upper()
    own_rows: list[MarketplaceSaleRow] = []
    other_stats: dict[str, list[Any]] = {}
    sale_invoice_totals: dict[str, Decimal] = {}
    for row in rows:
        if not row.is_return:
            invoice_key = (row.invoice_number or "").strip().upper()
            if invoice_key:
                row_total = (
                    abs(row.taxable_value)
                    + abs(row.cgst)
                    + abs(row.sgst)
                    + abs(row.igst)
                    + abs(row.cess)
                )
                sale_invoice_totals[invoice_key] = (
                    sale_invoice_totals.get(invoice_key, ZERO) + row_total
                )
        seller = (row.seller_gstin or "").strip().upper()
        if brand and seller and seller != brand:
            stats = other_stats.get(seller)
            if stats is None:
                other_stats[seller] = [1, abs(row.taxable_value)]
            else:
                stats[0] = int(stats[0]) + 1
                stats[1] = Decimal(stats[1]) + abs(row.taxable_value)
        else:
            own_rows.append(row)

    main_month = main_month_for_rows(own_rows) or main_month_for_rows(rows)
    seller_state_code = _state_code(brand_state)
    seller_prefix = ""
    if brand and brand[:2] in GST_STATE_PREFIX_MAP:
        seller_prefix = brand[:2]
    else:
        seller_prefix = _STATE_TO_GST_PREFIX.get(seller_state_code, "")

    periods: set[str] = set()
    doc_rows: dict[tuple[str, bool, str], list[_DocRow]] = {}
    doc_order: list[tuple[str, bool, str]] = []
    for row in own_rows:
        is_ret = bool(row.is_return)
        if is_ret:
            if row.credit_note_date is not None:
                period = _period_of(row.credit_note_date)
            else:
                invoice_period = _period_of(row.invoice_date)
                if main_month:
                    period = max(
                        [main_month, invoice_period], key=_period_sort_key
                    )
                else:
                    period = invoice_period
        else:
            period = _period_of(row.invoice_date)
        periods.add(period)

        if is_ret:
            if row.credit_note_date is not None:
                doc_date = row.credit_note_date
            else:
                invoice_period = _period_of(row.invoice_date)
                if invoice_period == period:
                    doc_date = row.invoice_date
                else:
                    doc_date = _last_day_of_period(period)
        else:
            doc_date = row.invoice_date

        raw_invoice = (row.invoice_number or "").strip()
        legal_invoice = legal_document_number(raw_invoice) if raw_invoice else ""
        if is_ret:
            credit_note_raw = (row.credit_note_no or "").strip()
            if credit_note_raw:
                doc_no = legal_document_number(credit_note_raw)
            else:
                base = legal_invoice
                if not base and row.order_id.strip():
                    base = legal_document_number(row.order_id.strip())
                doc_no = (
                    legal_document_number(f"CN-{base}")
                    if base
                    else legal_document_number("CN")
                )
            orig_doc_no = legal_invoice
        else:
            if not legal_invoice:
                if row.order_id.strip():
                    legal_invoice = legal_document_number(row.order_id.strip())
                else:
                    legal_invoice = legal_document_number("")
            doc_no = legal_invoice
            orig_doc_no = ""
        doc_key = doc_no.upper()
        group_key = (period, is_ret, doc_key)
        entry = _DocRow(
            row=row,
            period=period,
            doc_no=doc_no,
            doc_key=doc_key,
            orig_doc_no=orig_doc_no,
            is_return=is_ret,
            doc_date=doc_date,
        )
        if group_key not in doc_rows:
            doc_rows[group_key] = []
            doc_order.append(group_key)
        doc_rows[group_key].append(entry)

    if other_stats and main_month:
        periods.add(main_month)

    raw_problems_by_period: dict[str, list[ReconciliationException]] = {
        period: [] for period in periods
    }
    for gstin in sorted(other_stats):
        count_raw, amount_raw = other_stats[gstin]
        count = int(count_raw)
        amount = Decimal(amount_raw)
        problem_period = main_month or next(iter(sorted(periods)), "")
        if problem_period:
            raw_problems_by_period.setdefault(problem_period, []).append(
                _review_problem(
                    code="MARKETPLACE_OTHER_GSTIN",
                    narration=(
                        f"{count} {label} rows (Rs {_fmt_money(amount)}) belong to GST number "
                        f"{gstin}. They go in that number's return, not this one."
                    ),
                    amount=amount,
                    metadata={
                        "period": problem_period,
                        "gstin": gstin,
                        "row_count": count,
                        "left_out": True,
                    },
                )
            )

    invoices_total: dict[str, int] = {period: 0 for period in periods}
    invoices_included: dict[str, int] = {period: 0 for period in periods}
    lines_by_period: dict[str, list[GSPOutwardSupplyLine]] = {
        period: [] for period in periods
    }

    for group_key in doc_order:
        entries = doc_rows[group_key]
        if not entries:
            continue
        period, _is_return_flag, _doc_key = group_key
        invoices_total[period] = invoices_total.get(period, 0) + 1
        evaluated: list[_EvalRow] = []
        doc_issue: ReconciliationException | None = None
        for doc_row in entries:
            ev, issue = _evaluate_row(
                doc_row,
                channel_label=label,
                brand_gstin=brand,
                brand_state=brand_state,
            )
            if issue is not None:
                doc_issue = issue
                break
            if ev is not None:
                evaluated.append(ev)
        if doc_issue is not None:
            raw_problems_by_period.setdefault(period, []).append(doc_issue)
            continue
        if not evaluated:
            continue

        display = (
            entries[0].doc_no
            or entries[0].row.invoice_number
            or "(no invoice number)"
        )
        place_values = {ev.place_of_supply for ev in evaluated}
        customer_values = {
            (ev.doc.row.buyer_gstin or "").strip().upper() for ev in evaluated
        }
        if len(place_values) > 1 or len(customer_values) > 1:
            total_taxable = sum(
                (abs(ev.doc.row.taxable_value) for ev in evaluated), ZERO
            )
            raw_problems_by_period.setdefault(period, []).append(
                _review_problem(
                    code="MARKETPLACE_INVOICE_UNCLEAR",
                    narration=(
                        f"{label} invoice {display} has rows for more than one state or "
                        "customer, so it is not in the return yet."
                    ),
                    amount=total_taxable,
                    metadata={
                        "period": period,
                        "doc_key": entries[0].doc_key,
                        "invoice_number": display,
                        "is_return": entries[0].is_return,
                        "left_out": True,
                    },
                )
            )
            continue

        invoices_included[period] = invoices_included.get(period, 0) + 1

        invalid_buyer = ""
        invalid_buyer_row_number = entries[0].row.row_number
        for ev in evaluated:
            raw_buyer = (ev.doc.row.buyer_gstin or "").strip().upper()
            if raw_buyer and not validate_gstin(raw_buyer).valid:
                invalid_buyer = raw_buyer
                invalid_buyer_row_number = ev.doc.row.row_number
                break
        if invalid_buyer:
            total_taxable = sum(
                (abs(ev.doc.row.taxable_value) for ev in evaluated), ZERO
            )
            raw_problems_by_period.setdefault(period, []).append(
                _review_problem(
                    code="MARKETPLACE_BUYER_GSTIN_INVALID",
                    narration=(
                        f"{label} invoice {display} has a customer GST number that is not "
                        f"valid ({invalid_buyer}). It counts as a sale without a GST "
                        "number, so this customer cannot claim the GST."
                    ),
                    amount=total_taxable,
                    metadata={
                        "period": period,
                        "doc_key": entries[0].doc_key,
                        "invoice_number": display,
                        "row_number": invalid_buyer_row_number,
                        "is_return": entries[0].is_return,
                        "left_out": False,
                        "buyer_gstin": invalid_buyer,
                    },
                )
            )

        return_special = False
        if entries[0].is_return:
            any_valid_buyer = any(ev.buyer_valid for ev in evaluated)
            another_state = bool(
                seller_prefix and evaluated[0].place_of_supply != seller_prefix
            )
            invoice_key = (entries[0].row.invoice_number or "").strip().upper()
            if invoice_key and invoice_key in sale_invoice_totals:
                invoice_total = sale_invoice_totals[invoice_key]
            else:
                invoice_total = sum(
                    (
                        abs(entry.row.taxable_value)
                        + abs(entry.row.cgst)
                        + abs(entry.row.sgst)
                        + abs(entry.row.igst)
                        + abs(entry.row.cess)
                        for entry in entries
                    ),
                    ZERO,
                )
            return_special = (
                not any_valid_buyer
                and another_state
                and invoice_total > B2CL_INVOICE_THRESHOLD_INR
            )

        grouped_lines: dict[tuple[Decimal, str], list[_EvalRow]] = {}
        line_order: list[tuple[Decimal, str]] = []
        for ev in evaluated:
            hsn = (ev.doc.row.hsn_code or "").strip()
            line_key = (ev.rate, hsn)
            if line_key not in grouped_lines:
                grouped_lines[line_key] = []
                line_order.append(line_key)
            grouped_lines[line_key].append(ev)
        for line_key in line_order:
            group = grouped_lines[line_key]
            first = group[0]
            rate, hsn = line_key
            taxable_sum = sum(
                (abs(item.doc.row.taxable_value) for item in group), ZERO
            )
            cgst_sum = sum((abs(item.doc.row.cgst) for item in group), ZERO)
            sgst_sum = sum((abs(item.doc.row.sgst) for item in group), ZERO)
            igst_sum = sum((abs(item.doc.row.igst) for item in group), ZERO)
            cess_sum = sum((abs(item.doc.row.cess) for item in group), ZERO)
            qty_sum = sum((abs(item.doc.row.quantity) for item in group), ZERO)
            kind = first.supply_kind
            cdnur_typ = ""
            if return_special:
                kind = "cdnur_credit_note"
                cdnur_typ = "B2CL"
            line = GSPOutwardSupplyLine(
                doc_no=first.doc.doc_no,
                invoice_number=first.doc.doc_no,
                supply_kind=kind,
                recipient_gstin=first.recipient_gstin,
                place_of_supply=first.place_of_supply,
                hsn_code=hsn,
                taxable_value=_q(taxable_sum),
                cgst=_q(cgst_sum),
                sgst=_q(sgst_sum),
                igst=_q(igst_sum),
                doc_date=first.doc.doc_date,
                uqc="PCS",
                quantity=qty_sum,
                gst_rate_pct=rate,
                cess=_q(cess_sum),
                reverse_charge=False,
                inv_typ="R",
                orig_doc_no=first.doc.orig_doc_no if first.doc.is_return else "",
                cdnur_typ=cdnur_typ,
                order_id=_one_order_id([item.doc.row for item in group]),
            )
            lines_by_period.setdefault(period, []).append(line)

    problems_by_period: dict[str, tuple[ReconciliationException, ...]] = {}
    for period in sorted(periods, key=_period_sort_key, reverse=True):
        period_problems = raw_problems_by_period.get(period, [])
        if period_problems:
            problems_by_period[period] = tuple(period_problems)

    final_lines: dict[str, tuple[GSPOutwardSupplyLine, ...]] = {}
    for period in sorted(periods, key=_period_sort_key, reverse=True):
        period_lines = lines_by_period.get(period, [])
        if period_lines:
            final_lines[period] = tuple(period_lines)

    return MarketplaceGstSales(
        lines_by_period=final_lines,
        problems_by_period=problems_by_period,
        invoices_total={
            period: invoices_total.get(period, 0)
            for period in sorted(periods, key=_period_sort_key, reverse=True)
        },
        invoices_included={
            period: invoices_included.get(period, 0)
            for period in sorted(periods, key=_period_sort_key, reverse=True)
        },
    )


def marketplace_payouts(
    settlement: AmazonSettlementParseResult
    | FlipkartSettlementParseResult
    | ChannelSettlementParseResult,
) -> list[MarketplacePayout]:
    """The amounts a settlement file says were sent to the bank, one per transfer.

    A file Lemon could not read fully gives none: a part total must not replace a saved one.
    """
    if settlement.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
        return []
    found: list[tuple[str, str, date | None, Decimal]] = []
    if isinstance(settlement, AmazonSettlementParseResult):
        if settlement.currency.strip().upper() == "INR":
            found.append(
                (
                    "amazon_in",
                    settlement.settlement_id.strip(),
                    settlement.deposit_date,
                    settlement.net_payout_amount,
                )
            )
    elif isinstance(settlement, ChannelSettlementParseResult):
        ch_totals: dict[str, Decimal] = {}
        ch_paid_on: dict[str, date] = {}
        for ch_row in settlement.rows:
            ref = ch_row.utr_or_ref.strip().upper()
            if not ref:
                continue
            ch_totals[ref] = ch_totals.get(ref, ZERO) + ch_row.net_payout_amount
            if ch_row.payment_date is not None:
                ch_paid_on[ref] = max(ch_row.payment_date, ch_paid_on.get(ref, ch_row.payment_date))
        found.extend(
            (settlement.channel.value, ref, ch_paid_on.get(ref), total)
            for ref, total in ch_totals.items()
        )
    else:
        totals: dict[str, Decimal] = {}
        paid_on: dict[str, date] = {}
        for row in settlement.rows:
            neft = row.neft_id.strip().upper()
            if not neft:
                continue
            totals[neft] = totals.get(neft, ZERO) + row.bank_settlement_value
            if row.payment_date is not None:
                paid_on[neft] = max(row.payment_date, paid_on.get(neft, row.payment_date))
        found.extend(("flipkart", neft, paid_on.get(neft), total) for neft, total in totals.items())
    return [
        MarketplacePayout(channel=channel, reference=reference, paid_on=on, amount=amount)
        for channel, reference, on, amount in found
        if reference and on is not None and _is_safe_decimal(amount, MAX_SAFE_MONEY) and amount > ZERO
    ]
