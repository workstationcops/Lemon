"""Deterministic Razorpay Settlement Recon CSV & API payload parser (exact Decimal)."""

from __future__ import annotations

import csv
import json
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
from typing import Any

from src.ingest.shopify_csv import parse_date_safe, parse_decimal
from src.schema import RazorpaySettlement

ZERO = Decimal("0.00")
PAISE_DIVISOR = Decimal("100")
IST_TZ = timezone(timedelta(hours=5, minutes=30))


def _first_present(row: dict[str, str | None], *keys: str) -> str:
    for key in keys:
        val = row.get(key)
        if val is not None and val.strip():
            return val.strip()
    return ""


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


def parse_razorpay_settlement_csv(
    csv_text: str,
    default_date: date | None = None,
) -> list[RazorpaySettlement]:
    """Parse Razorpay Settlement Reconciliation CSV (Rupee amounts) into RazorpaySettlement."""
    if not csv_text or not csv_text.strip():
        return []

    fallback_date = default_date or date.today()
    reader = csv.DictReader(StringIO(csv_text.lstrip("\ufeff")))
    settlements: list[RazorpaySettlement] = []

    for raw in reader:
        entity_id = _first_present(raw, "entity_id", "Entity ID", "Payment ID", "payment_id")
        order_id = _first_present(
            raw,
            "order_receipt",
            "Order Receipt",
            "order_id",
            "Order ID",
            "Shopify Order ID",
        )
        if not order_id:
            order_id = _extract_order_from_notes(_first_present(raw, "notes", "Notes"))
        if not entity_id and not order_id:
            continue

        tx_type = (
            _first_present(raw, "type", "Type", "transaction_type") or "payment"
        ).lower()
        gross_amount = parse_decimal(
            _first_present(raw, "amount", "Amount", "Gross Amount", "gross_amount"),
            ZERO,
        )
        gateway_fee = parse_decimal(
            _first_present(raw, "fee", "Fee", "Gateway Fee", "gateway_fee"),
            ZERO,
        )
        gateway_tax = parse_decimal(
            _first_present(raw, "tax", "Tax", "GST", "Gateway Tax", "gateway_tax"),
            ZERO,
        )

        # Real Razorpay CSVs populate credit=0.00 alongside debit=1050.00 on refund/chargeback rows.
        credit_raw = _first_present(raw, "credit", "Credit", "Net Credit", "net_credit")
        debit_raw = _first_present(raw, "debit", "Debit")
        credit_val = parse_decimal(credit_raw, ZERO) if credit_raw else ZERO
        debit_val = parse_decimal(debit_raw, ZERO) if debit_raw else ZERO

        if credit_val != ZERO:
            net_credit = credit_val
        elif debit_val != ZERO:
            net_credit = -abs(debit_val)
        elif credit_raw or debit_raw:
            net_credit = ZERO
        elif tx_type == "refund":
            net_credit = -(gross_amount + gateway_fee + gateway_tax)
        else:
            net_credit = gross_amount - gateway_fee - gateway_tax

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
                settlement_date=(
                    parse_date_safe(settled_at_raw, fallback_date) if settled_at_raw else None
                ),
            )
        )

    return settlements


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
        notes = item.get("notes")
        order_ref = str(item.get("order_receipt") or "")
        if not order_ref and isinstance(notes, dict):
            order_ref = str(notes.get("shopify_order_id") or notes.get("order_id") or "")
        if not order_ref:
            order_ref = str(item.get("order_id") or "")

        tx_type = str(item.get("type") or "payment").lower()
        gross = Decimal(str(item.get("amount", 0))) / PAISE_DIVISOR
        fee = Decimal(str(item.get("fee", 0))) / PAISE_DIVISOR
        tax = Decimal(str(item.get("tax", 0))) / PAISE_DIVISOR

        credit_paise = item.get("credit")
        debit_paise = item.get("debit")
        if credit_paise is not None and int(credit_paise) != 0:
            net_credit = Decimal(str(credit_paise)) / PAISE_DIVISOR
        elif debit_paise is not None and int(debit_paise) != 0:
            net_credit = -(abs(Decimal(str(debit_paise))) / PAISE_DIVISOR)
        elif tx_type == "refund":
            net_credit = -(gross + fee + tax)
        else:
            net_credit = gross - fee - tax

        settled_ts = item.get("settled_at")
        settled_date: date | None = None
        if isinstance(settled_ts, int) and settled_ts > 0:
            settled_date = datetime.fromtimestamp(settled_ts, tz=IST_TZ).date()

        settlements.append(
            RazorpaySettlement(
                entity_id=entity_id,
                order_id=order_ref,
                transaction_type=tx_type,
                gross_amount=gross,
                gateway_fee=fee,
                gateway_tax=tax,
                net_credit=net_credit,
                settlement_utr=str(item.get("settlement_utr") or ""),
                settlement_date=settled_date,
            )
        )

    return settlements
