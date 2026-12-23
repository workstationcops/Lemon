"""Deterministic Razorpay Settlement Recon CSV & API payload parser (exact Decimal)."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from decimal import Decimal
from io import StringIO
from typing import Any

from src.ingest.sales_files import (
    AmountTooLargeError,
    SalesFileError,
    canonical_lookup,
    canonicalize_row,
    first_present_with_key,
    read_csv_rows,
)
from src.ingest.shopify_csv import IST_TZ, parse_decimal, parse_optional_ist_date
from src.schema import RazorpaySettlement

ZERO = Decimal("0.00")
PAISE_DIVISOR = Decimal("100")
ONE_PAISA = Decimal("0.01")
TAX_BASE_MULTIPLIER = Decimal("18")
TAX_WITH_GST_MULTIPLIER = Decimal("118")
RAZORPAY_FILE_LABEL = "Razorpay settlement file"

RAZORPAY_KNOWN_COLUMNS: frozenset[str] = frozenset(
    {
        "entity_id",
        "Entity ID",
        "Payment ID",
        "payment_id",
        "order_receipt",
        "Order Receipt",
        "order_id",
        "Order ID",
        "Shopify Order ID",
        "notes",
        "Notes",
        "type",
        "Type",
        "transaction_type",
        "amount",
        "Amount",
        "Gross Amount",
        "gross_amount",
        "fee",
        "Fee",
        "Gateway Fee",
        "gateway_fee",
        "fee (exclusive tax)",
        "tax",
        "Tax",
        "GST",
        "Gateway Tax",
        "gateway_tax",
        "credit",
        "Credit",
        "Net Credit",
        "net_credit",
        "debit",
        "Debit",
        "settlement_utr",
        "Settlement UTR",
        "UTR",
        "utr",
        "settled_at",
        "Settled At",
        "settlement_date",
        "Settlement Date",
        "currency",
        "settled",
        "settlement_id",
        "description",
        "method",
        "created_at",
    }
)

RAZORPAY_REQUIRED: tuple[tuple[str, ...], ...] = (
    ("entity_id", "Entity ID", "Payment ID", "payment_id"),
    ("amount", "Amount", "Gross Amount", "gross_amount"),
)
_RAZORPAY_CANONICAL_HEADERS = canonical_lookup(RAZORPAY_KNOWN_COLUMNS)

_NOTE_REFERENCE_KEY_PARTS = ("order", "receipt", "reference", "shopify")


def _first_present(row: Mapping[str, str | None], *keys: str) -> str:
    _, value = first_present_with_key(row, *keys)
    return value


def _row_number(
    row: Mapping[str, str | None],
    keys: tuple[str, ...],
    row_number: int,
    default: Decimal = ZERO,
) -> Decimal:
    key, value = first_present_with_key(row, *keys)
    if not key:
        return default
    try:
        return parse_decimal(value, default)
    except ValueError as exc:
        problem = "is too large" if isinstance(exc, AmountTooLargeError) else "is not a number"
        raise SalesFileError(
            f"Row {row_number} of the {RAZORPAY_FILE_LABEL}: '{value}' in the column "
            f"'{key}' {problem}. Fix it or export the file again.",
            code="BAD_VALUE",
            row=row_number,
            column=key,
        ) from exc


def split_fee_and_gst(
    *,
    gross: Decimal,
    fee: Decimal,
    tax: Decimal,
    net_credit: Decimal | None,
    is_refund: bool,
) -> Decimal:
    """Return the fee without GST. ``net_credit`` is None when no credit/debit cell exists."""
    if tax <= ZERO or fee < tax:
        return fee
    if net_credit is not None:
        target = abs(net_credit)
        if is_refund:
            if abs(target - (gross + fee + tax)) <= ONE_PAISA:
                return fee
            if abs(target - (gross + fee)) <= ONE_PAISA:
                return fee - tax
            return fee
        if abs(target - (gross - fee - tax)) <= ONE_PAISA:
            return fee
        if abs(target - (gross - fee)) <= ONE_PAISA:
            return fee - tax
        return fee
    if abs(tax * TAX_WITH_GST_MULTIPLIER - fee * TAX_BASE_MULTIPLIER) <= (
        TAX_WITH_GST_MULTIPLIER * ONE_PAISA
    ):
        return fee - tax
    return fee


def _extract_order_from_notes(raw_notes: str) -> str:
    """Extract Shopify order ID from plain string or JSON Razorpay notes column."""
    cleaned = raw_notes.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("{"):
        try:
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                return str(
                    parsed.get("shopify_order_id")
                    or parsed.get("order_id")
                    or parsed.get("order_receipt")
                    or ""
                ).strip()
        except json.JSONDecodeError:
            pass
    return cleaned


def _notes_reference_values(raw_notes: str) -> list[str]:
    cleaned = raw_notes.strip()
    if not cleaned:
        return []
    if cleaned.startswith("{"):
        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            values: list[str] = []
            for key, value in parsed.items():
                key_text = str(key).lower()
                if not any(part in key_text for part in _NOTE_REFERENCE_KEY_PARTS):
                    continue
                if value is None:
                    continue
                text = str(value).strip()
                if text:
                    values.append(text)
            return values
    return [cleaned]


def _api_notes_reference_values(notes: Any) -> list[str]:
    if isinstance(notes, dict):
        values: list[str] = []
        for key, value in notes.items():
            key_text = str(key).lower()
            if not any(part in key_text for part in _NOTE_REFERENCE_KEY_PARTS):
                continue
            if value is None:
                continue
            text = str(value).strip()
            if text:
                values.append(text)
        return values
    if isinstance(notes, str):
        return _notes_reference_values(notes)
    return []


def _build_match_references(
    *,
    order_receipt: str,
    notes_values: Iterable[str],
    order_id: str,
    payment_id: str,
    entity_id: str,
) -> tuple[str, ...]:
    references: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        cleaned = raw.strip()
        if not cleaned or cleaned in seen:
            return
        seen.add(cleaned)
        references.append(cleaned)

    add(order_receipt)
    for value in notes_values:
        add(value)
    add(order_id)
    add(payment_id)
    add(entity_id)
    return tuple(references)


def _exclusive_fee_key(row: Mapping[str, str | None]) -> str:
    for key in row:
        if isinstance(key, str) and key.strip().lower() == "fee (exclusive tax)":
            return key
    return ""


def _settlements_from_rows(
    rows: Iterable[tuple[int, Mapping[str, str | None]]],
) -> list[RazorpaySettlement]:
    settlements: list[RazorpaySettlement] = []

    for row_number, raw in rows:
        entity_id = _first_present(raw, "entity_id", "Entity ID", "Payment ID", "payment_id")
        payment_id = _first_present(raw, "payment_id")
        order_receipt = _first_present(raw, "order_receipt", "Order Receipt")
        raw_order_id = _first_present(
            raw,
            "order_id",
            "Order ID",
            "Shopify Order ID",
        )
        order_id = _first_present(
            raw,
            "order_receipt",
            "Order Receipt",
            "order_id",
            "Order ID",
            "Shopify Order ID",
        )
        notes_raw = _first_present(raw, "notes", "Notes")
        if not order_id:
            order_id = _extract_order_from_notes(notes_raw)
        if not entity_id and not order_id:
            continue

        tx_type = (
            _first_present(raw, "type", "Type", "transaction_type") or "payment"
        ).lower()
        gross_amount = _row_number(
            raw,
            ("amount", "Amount", "Gross Amount", "gross_amount"),
            row_number,
            ZERO,
        )
        exclusive_key = _exclusive_fee_key(raw)
        if exclusive_key:
            raw_fee = _row_number(raw, (exclusive_key,), row_number, ZERO)
            fee_already_exclusive = True
        else:
            raw_fee = _row_number(
                raw,
                ("fee", "Fee", "Gateway Fee", "gateway_fee"),
                row_number,
                ZERO,
            )
            fee_already_exclusive = False
        gateway_tax = _row_number(
            raw,
            ("tax", "Tax", "GST", "Gateway Tax", "gateway_tax"),
            row_number,
            ZERO,
        )

        # Real Razorpay CSVs populate credit=0.00 alongside debit=1050.00 on refund/chargeback rows.
        credit_key, _ = first_present_with_key(
            raw, "credit", "Credit", "Net Credit", "net_credit"
        )
        debit_key, _ = first_present_with_key(raw, "debit", "Debit")
        credit_val = (
            _row_number(raw, (credit_key,), row_number, ZERO) if credit_key else ZERO
        )
        debit_val = _row_number(raw, (debit_key,), row_number, ZERO) if debit_key else ZERO
        has_net_cells = bool(credit_key or debit_key)
        net_from_cells: Decimal | None = None
        if has_net_cells:
            if credit_val != ZERO:
                net_from_cells = credit_val
            elif debit_val != ZERO:
                net_from_cells = -abs(debit_val)
            else:
                net_from_cells = ZERO

        is_refund = tx_type == "refund"
        if fee_already_exclusive:
            gateway_fee = raw_fee
        else:
            gateway_fee = split_fee_and_gst(
                gross=gross_amount,
                fee=raw_fee,
                tax=gateway_tax,
                net_credit=net_from_cells,
                is_refund=is_refund,
            )
        if net_from_cells is not None:
            net_credit = net_from_cells
        elif is_refund:
            net_credit = -(gross_amount + gateway_fee + gateway_tax)
        else:
            net_credit = gross_amount - gateway_fee - gateway_tax

        match_references = _build_match_references(
            order_receipt=order_receipt,
            notes_values=_notes_reference_values(notes_raw),
            order_id=raw_order_id,
            payment_id=payment_id,
            entity_id=entity_id,
        )

        settlement_utr = _first_present(
            raw,
            "settlement_utr",
            "Settlement UTR",
            "UTR",
            "utr",
        )
        settled_at_raw = _first_present(
            raw,
            "settled_at",
            "Settled At",
            "settlement_date",
            "Settlement Date",
        )

        date_parse_errors: list[str] = []
        settlement_date: date | None = None
        if settled_at_raw:
            try:
                settlement_date = parse_optional_ist_date(settled_at_raw)
            except ValueError:
                settlement_date = None
                date_parse_errors.append(f"settled_at={settled_at_raw!r}")

        settlements.append(
            RazorpaySettlement(
                entity_id=entity_id,
                order_id=order_id,
                transaction_type=tx_type,
                gross_amount=gross_amount,
                gateway_fee=gateway_fee,
                gateway_tax=gateway_tax,
                net_credit=net_credit,
                settlement_utr=settlement_utr,
                settlement_date=settlement_date,
                date_parse_errors=tuple(date_parse_errors),
                payment_id=payment_id,
                match_references=match_references,
            )
        )

    return settlements


def parse_razorpay_settlement_csv(
    csv_text: str,
    default_date: date | None = None,
) -> list[RazorpaySettlement]:
    """Parse Razorpay Settlement Reconciliation CSV (Rupee amounts) into RazorpaySettlement."""
    if not csv_text or not csv_text.strip():
        return []

    _ = default_date  # preserved for API compatibility; invalid dates never silently fall back
    reader = csv.DictReader(StringIO(csv_text.lstrip("\ufeff")))
    return _settlements_from_rows(
        (
            (reader.line_num, canonicalize_row(raw, _RAZORPAY_CANONICAL_HEADERS))
            for raw in reader
        )
    )


def read_razorpay_settlements(csv_text: str) -> list[RazorpaySettlement]:
    """Strictly validate and parse an optional Razorpay settlement export CSV."""
    if not csv_text or not csv_text.removeprefix("\ufeff").strip():
        return []
    rows = read_csv_rows(
        csv_text,
        file_label=RAZORPAY_FILE_LABEL,
        known_columns=RAZORPAY_KNOWN_COLUMNS,
        required=RAZORPAY_REQUIRED,
    )
    if not rows:
        raise SalesFileError(
            "The Razorpay settlement file has no rows in it. Choose the right dates and "
            "export again.",
            code="NO_ORDERS",
        )
    return _settlements_from_rows(rows)


def parse_razorpay_recon_api_payload(payload: dict[str, Any]) -> list[RazorpaySettlement]:
    """Normalize live Razorpay GET /v1/settlements/recon JSON response (paise -> exact Rupees).

    Converts settled_at Unix timestamps using IST (UTC+05:30) for Indian GST period accuracy.
    Pure data adapter: performs zero HTTP calls so network access remains strictly inside src/ai/.
    """
    items = payload.get("items", [])
    if not isinstance(items, list):
        return []

    settlements: list[RazorpaySettlement] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        entity_id = str(item.get("entity_id") or "")
        payment_id = str(item.get("payment_id") or "").strip()
        notes = item.get("notes")
        order_receipt = str(item.get("order_receipt") or "")
        raw_order_id = str(item.get("order_id") or "")
        order_ref = order_receipt
        if not order_ref and isinstance(notes, dict):
            order_ref = str(notes.get("shopify_order_id") or notes.get("order_id") or "")
        if not order_ref:
            order_ref = raw_order_id

        tx_type = str(item.get("type") or "payment").lower()
        gross = Decimal(str(item.get("amount", 0))) / PAISE_DIVISOR
        fee = Decimal(str(item.get("fee", 0))) / PAISE_DIVISOR
        tax = Decimal(str(item.get("tax", 0))) / PAISE_DIVISOR

        credit_paise = item.get("credit")
        debit_paise = item.get("debit")
        has_net_cells = credit_paise is not None or debit_paise is not None
        net_from_cells: Decimal | None = None
        if has_net_cells:
            if credit_paise is not None and int(credit_paise) != 0:
                net_from_cells = Decimal(str(credit_paise)) / PAISE_DIVISOR
            elif debit_paise is not None and int(debit_paise) != 0:
                net_from_cells = -(abs(Decimal(str(debit_paise))) / PAISE_DIVISOR)
            else:
                net_from_cells = ZERO

        is_refund = tx_type == "refund"
        normalised_fee = split_fee_and_gst(
            gross=gross,
            fee=fee,
            tax=tax,
            net_credit=net_from_cells,
            is_refund=is_refund,
        )
        if net_from_cells is not None:
            net_credit = net_from_cells
        elif is_refund:
            net_credit = -(gross + normalised_fee + tax)
        else:
            net_credit = gross - normalised_fee - tax

        match_references = _build_match_references(
            order_receipt=order_receipt,
            notes_values=_api_notes_reference_values(notes),
            order_id=raw_order_id,
            payment_id=payment_id,
            entity_id=entity_id,
        )

        settled_raw = item.get("settled_at")
        settled_date: date | None = None
        date_parse_errors: list[str] = []
        if settled_raw is not None and not (
            isinstance(settled_raw, str) and not settled_raw.strip()
        ):
            if (
                isinstance(settled_raw, int)
                and not isinstance(settled_raw, bool)
                and settled_raw > 0
            ):
                settled_date = datetime.fromtimestamp(settled_raw, tz=IST_TZ).date()
            elif isinstance(settled_raw, str):
                try:
                    settled_date = parse_optional_ist_date(settled_raw)
                except ValueError:
                    settled_date = None
                    date_parse_errors.append(f"settled_at={settled_raw!r}")
            else:
                date_parse_errors.append(f"settled_at={settled_raw!r}")

        settlements.append(
            RazorpaySettlement(
                entity_id=entity_id,
                order_id=order_ref,
                transaction_type=tx_type,
                gross_amount=gross,
                gateway_fee=normalised_fee,
                gateway_tax=tax,
                net_credit=net_credit,
                settlement_utr=str(item.get("settlement_utr") or ""),
                settlement_date=settled_date,
                date_parse_errors=tuple(date_parse_errors),
                payment_id=payment_id,
                match_references=match_references,
            )
        )

    return settlements
