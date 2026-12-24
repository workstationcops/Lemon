"""Deterministic Shiprocket Order & COD Remittance CSV parser using exact Decimal."""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal
from io import StringIO

from src.ingest.sales_files import (
    AmountTooLargeError,
    SalesFileError,
    canonical_lookup,
    canonicalize_row,
    first_present_with_key,
    read_csv_rows,
)
from src.ingest.shopify_csv import parse_decimal, parse_optional_ist_date
from src.schema import PaymentMode, ShipmentStatus, ShiprocketShipment

ZERO = Decimal("0.00")
SHIPROCKET_FILE_LABEL = "Shiprocket orders file"
COD_WORD_PATTERN = re.compile(r"\bcod\b", re.IGNORECASE)
DELIVERED_WORD_PATTERN = re.compile(r"\bdelivered\b", re.IGNORECASE)
UNDELIVERED_PATTERN = re.compile(
    r"\b(?:undelivered|not\s+delivered|delivery\s+failed|failed\s+delivery|ndr)\b",
    re.IGNORECASE,
)

SHIPROCKET_KNOWN_COLUMNS: frozenset[str] = frozenset(
    {
        "Channel Order ID",
        "Shopify Order ID",
        "Order ID",
        "Order Id",
        "order_id",
        "AWB Code",
        "AWB",
        "Waybill",
        "awb",
        "Status",
        "Shipment Status",
        "Order Status",
        "status",
        "COD Payable Amount",
        "COD Amount",
        "cod_amount",
        "Order Total",
        "Order Amount",
        "Invoice Value",
        "order_amount",
        "Payment Method",
        "Payment Mode",
        "payment_mode",
        "Remitted Amount",
        "COD Remitted",
        "Remittance Amount",
        "cod_remitted_amount",
        "UTR",
        "Remittance UTR",
        "UTR Number",
        "remittance_utr",
        "Remittance Date",
        "remittance_date",
        "Shipped Date",
        "Dispatch Date",
        "Pickup Date",
        "dispatch_date",
        "RTO Delivered Date",
        "RTO Date",
        "rto_delivered_date",
        "Courier Company",
        "Courier Name",
        "Courier",
        "Freight Charges",
        "Forward Freight",
        "Applied Freight",
        "forward_freight",
        "RTO Charges",
        "RTO Freight",
        "rto_freight",
        "Weight Discrepancy",
        "Excess Weight Charge",
        "Weight Discrepancy Charge",
        "weight_discrepancy_charge",
        "fee (exclusive tax)",
        "description",
        "settlement_id",
        "settled",
        "created_at",
        "currency",
        "method",
        "payment_id",
    }
)

SHIPROCKET_REQUIRED: tuple[tuple[str, ...], ...] = (
    ("Channel Order ID", "Shopify Order ID", "Order ID", "Order Id", "order_id"),
    ("Status", "Shipment Status", "Order Status", "status"),
)
_SHIPROCKET_CANONICAL_HEADERS = canonical_lookup(SHIPROCKET_KNOWN_COLUMNS)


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
            f"Row {row_number} of the {SHIPROCKET_FILE_LABEL}: '{value}' in the column "
            f"'{key}' {problem}. Fix it or export the file again.",
            code="BAD_VALUE",
            row=row_number,
            column=key,
        ) from exc


def _plain_status(raw_status: str) -> str:
    return " ".join(raw_status.strip().lower().replace("_", " ").replace("-", " ").split())


def _is_rto(plain_status: str) -> bool:
    return "rto" in plain_status or "to origin" in plain_status


def is_customer_return(raw_status: str) -> bool:
    """Whether the status is of the parcel a customer sends back, like 'RETURN DELIVERED'."""
    norm = _plain_status(raw_status)
    return norm.startswith("return") and not _is_rto(norm)


def _parse_shipment_status(raw_status: str) -> ShipmentStatus:
    """Map courier status strings strictly — never classify 'RTO Undelivered' as RTO_DELIVERED."""
    norm = _plain_status(raw_status)
    is_undelivered = bool(UNDELIVERED_PATTERN.search(norm))

    if _is_rto(norm):
        if is_undelivered:
            return ShipmentStatus.RTO_IN_TRANSIT
        if (
            DELIVERED_WORD_PATTERN.search(norm)
            or "received" in norm
            or "complete" in norm
        ):
            return ShipmentStatus.RTO_DELIVERED
        return ShipmentStatus.RTO_IN_TRANSIT

    if "cancel" in norm:
        return ShipmentStatus.CANCELLED
    if "lost" in norm or "damaged" in norm or "destroyed" in norm:
        return ShipmentStatus.LOST
    if is_undelivered:
        return ShipmentStatus.IN_TRANSIT
    if DELIVERED_WORD_PATTERN.search(norm):
        return ShipmentStatus.DELIVERED
    if "transit" in norm or "out for delivery" in norm or "picked" in norm:
        return ShipmentStatus.IN_TRANSIT
    return ShipmentStatus.DISPATCHED


def _parse_payment_mode(raw_mode: str, cod_amount: Decimal) -> PaymentMode:
    norm = raw_mode.strip().lower()
    if "partial" in norm:
        return PaymentMode.PARTIAL_COD
    if COD_WORD_PATTERN.search(norm) or "cash" in norm:
        return PaymentMode.COD
    if "prepaid" in norm:
        return PaymentMode.PREPAID
    return PaymentMode.COD if cod_amount > ZERO else PaymentMode.PREPAID


def _parse_shiprocket_date(
    field_name: str,
    raw_value: str,
    errors: list[str],
) -> date | None:
    if not raw_value.strip():
        return None
    try:
        return parse_optional_ist_date(raw_value)
    except ValueError:
        errors.append(f"{field_name}={raw_value!r}")
        return None


def _shipments_from_rows(
    rows: Iterable[tuple[int, Mapping[str, str | None]]],
) -> list[ShiprocketShipment]:
    shipments: list[ShiprocketShipment] = []

    for row_number, raw in rows:
        order_id = _first_present(
            raw,
            "Channel Order ID",
            "Shopify Order ID",
            "Order ID",
            "Order Id",
            "order_id",
        )
        awb = _first_present(raw, "AWB Code", "AWB", "Waybill", "awb")
        if not order_id and not awb:
            continue

        status_raw = _first_present(
            raw,
            "Status",
            "Shipment Status",
            "Order Status",
            "status",
        )
        cod_amount = _row_number(
            raw,
            ("COD Payable Amount", "COD Amount", "cod_amount"),
            row_number,
            ZERO,
        )
        order_amount = _row_number(
            raw,
            ("Order Total", "Order Amount", "Invoice Value", "order_amount"),
            row_number,
            cod_amount,
        )
        payment_raw = _first_present(raw, "Payment Method", "Payment Mode", "payment_mode")
        payment_mode = _parse_payment_mode(payment_raw, cod_amount)

        if payment_mode == PaymentMode.COD and cod_amount == ZERO and order_amount > ZERO:
            cod_amount = order_amount

        remitted_amount = _row_number(
            raw,
            (
                "Remitted Amount",
                "COD Remitted",
                "Remittance Amount",
                "cod_remitted_amount",
            ),
            row_number,
            ZERO,
        )
        remittance_utr = _first_present(
            raw,
            "UTR",
            "Remittance UTR",
            "UTR Number",
            "remittance_utr",
        )

        remittance_date_raw = _first_present(raw, "Remittance Date", "remittance_date")
        dispatch_date_raw = _first_present(
            raw,
            "Shipped Date",
            "Dispatch Date",
            "Pickup Date",
            "dispatch_date",
        )
        rto_date_raw = _first_present(
            raw,
            "RTO Delivered Date",
            "RTO Date",
            "rto_delivered_date",
        )

        date_parse_errors: list[str] = []
        remittance_date = _parse_shiprocket_date(
            "Remittance Date", remittance_date_raw, date_parse_errors
        )
        dispatch_date = _parse_shiprocket_date(
            "Shipped Date", dispatch_date_raw, date_parse_errors
        )
        rto_delivered_date = _parse_shiprocket_date(
            "RTO Delivered Date", rto_date_raw, date_parse_errors
        )

        shipments.append(
            ShiprocketShipment(
                order_id=order_id,
                awb=awb,
                courier_name=_first_present(raw, "Courier Company", "Courier Name", "Courier"),
                status=_parse_shipment_status(status_raw),
                is_customer_return=is_customer_return(status_raw),
                payment_mode=payment_mode,
                order_amount=order_amount,
                cod_amount=cod_amount,
                cod_remitted_amount=remitted_amount,
                remittance_utr=remittance_utr,
                remittance_date=remittance_date,
                forward_freight=_row_number(
                    raw,
                    (
                        "Freight Charges",
                        "Forward Freight",
                        "Applied Freight",
                        "forward_freight",
                    ),
                    row_number,
                    ZERO,
                ),
                rto_freight=_row_number(
                    raw,
                    ("RTO Charges", "RTO Freight", "rto_freight"),
                    row_number,
                    ZERO,
                ),
                weight_discrepancy_charge=_row_number(
                    raw,
                    (
                        "Weight Discrepancy",
                        "Excess Weight Charge",
                        "Weight Discrepancy Charge",
                        "weight_discrepancy_charge",
                    ),
                    row_number,
                    ZERO,
                ),
                dispatch_date=dispatch_date,
                rto_delivered_date=rto_delivered_date,
                date_parse_errors=tuple(date_parse_errors),
            )
        )

    return shipments


def parse_shiprocket_csv(
    csv_text: str,
    default_date: date | None = None,
) -> list[ShiprocketShipment]:
    """Parse Shiprocket Order / COD Remittance CSV into typed ShiprocketShipment records."""
    if not csv_text or not csv_text.strip():
        return []

    _ = default_date  # preserved for API compatibility; invalid dates never silently fall back
    reader = csv.DictReader(StringIO(csv_text.lstrip("\ufeff")))
    return _shipments_from_rows(
        (
            (reader.line_num, canonicalize_row(raw, _SHIPROCKET_CANONICAL_HEADERS))
            for raw in reader
        )
    )


def read_shiprocket_shipments(csv_text: str) -> list[ShiprocketShipment]:
    """Strictly validate and parse an optional Shiprocket orders export CSV."""
    if not csv_text or not csv_text.removeprefix("\ufeff").strip():
        return []
    rows = read_csv_rows(
        csv_text,
        file_label=SHIPROCKET_FILE_LABEL,
        known_columns=SHIPROCKET_KNOWN_COLUMNS,
        required=SHIPROCKET_REQUIRED,
    )
    if not rows:
        raise SalesFileError(
            "The Shiprocket orders file has no rows in it. Choose the right dates and "
            "export again.",
            code="NO_ORDERS",
        )
    return _shipments_from_rows(rows)
