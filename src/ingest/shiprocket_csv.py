"""Deterministic Shiprocket Order & COD Remittance CSV parser using exact Decimal."""

from __future__ import annotations

import csv
import re
from datetime import date
from decimal import Decimal
from io import StringIO

from src.ingest.shopify_csv import parse_decimal, parse_optional_ist_date
from src.schema import PaymentMode, ShipmentStatus, ShiprocketShipment

ZERO = Decimal("0.00")
COD_WORD_PATTERN = re.compile(r"\bcod\b", re.IGNORECASE)
DELIVERED_WORD_PATTERN = re.compile(r"\bdelivered\b", re.IGNORECASE)
UNDELIVERED_PATTERN = re.compile(
    r"\b(?:undelivered|not\s+delivered|delivery\s+failed|failed\s+delivery|ndr)\b",
    re.IGNORECASE,
)


def _first_present(row: dict[str, str | None], *keys: str) -> str:
    for key in keys:
        val = row.get(key)
        if val is not None and val.strip():
            return val.strip()
    return ""


def _parse_shipment_status(raw_status: str) -> ShipmentStatus:
    """Map courier status strings strictly — never classify 'RTO Undelivered' as RTO_DELIVERED."""
    norm = " ".join(raw_status.strip().lower().replace("_", " ").replace("-", " ").split())
    is_undelivered = bool(UNDELIVERED_PATTERN.search(norm))

    if "rto" in norm:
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


def parse_shiprocket_csv(
    csv_text: str,
    default_date: date | None = None,
) -> list[ShiprocketShipment]:
    """Parse Shiprocket Order / COD Remittance CSV into typed ShiprocketShipment records."""
    if not csv_text or not csv_text.strip():
        return []

    _ = default_date  # preserved for API compatibility; invalid dates never silently fall back
    reader = csv.DictReader(StringIO(csv_text.lstrip("\ufeff")))
    shipments: list[ShiprocketShipment] = []

    for raw in reader:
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
        cod_amount = parse_decimal(
            _first_present(raw, "COD Payable Amount", "COD Amount", "cod_amount"),
            ZERO,
        )
        order_amount = parse_decimal(
            _first_present(raw, "Order Total", "Order Amount", "Invoice Value", "order_amount"),
            cod_amount,
        )
        payment_raw = _first_present(raw, "Payment Method", "Payment Mode", "payment_mode")
        payment_mode = _parse_payment_mode(payment_raw, cod_amount)

        if payment_mode == PaymentMode.COD and cod_amount == ZERO and order_amount > ZERO:
            cod_amount = order_amount

        remitted_amount = parse_decimal(
            _first_present(
                raw,
                "Remitted Amount",
                "COD Remitted",
                "Remittance Amount",
                "cod_remitted_amount",
            ),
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
                payment_mode=payment_mode,
                order_amount=order_amount,
                cod_amount=cod_amount,
                cod_remitted_amount=remitted_amount,
                remittance_utr=remittance_utr,
                remittance_date=remittance_date,
                forward_freight=parse_decimal(
                    _first_present(
                        raw,
                        "Freight Charges",
                        "Forward Freight",
                        "Applied Freight",
                        "forward_freight",
                    ),
                    ZERO,
                ),
                rto_freight=parse_decimal(
                    _first_present(raw, "RTO Charges", "RTO Freight", "rto_freight"),
                    ZERO,
                ),
                weight_discrepancy_charge=parse_decimal(
                    _first_present(
                        raw,
                        "Weight Discrepancy",
                        "Excess Weight Charge",
                        "Weight Discrepancy Charge",
                        "weight_discrepancy_charge",
                    ),
                    ZERO,
                ),
                dispatch_date=dispatch_date,
                rto_delivered_date=rto_delivered_date,
                date_parse_errors=tuple(date_parse_errors),
            )
        )

    return shipments
