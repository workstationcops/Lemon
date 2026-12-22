"""Builders for realistic sales files, shared by the ship-readiness tests.

The Shopify header is the column order of a real "Orders" export (Admin > Orders > Export).
Every amount is a plain string, exactly as a founder's file would hold it.
"""

from __future__ import annotations

import csv
import io
from decimal import Decimal

SHOPIFY_COLS = [
    "Name", "Email", "Financial Status", "Paid at", "Fulfillment Status", "Fulfilled at",
    "Accepts Marketing", "Currency", "Subtotal", "Shipping", "Taxes", "Total", "Discount Code",
    "Discount Amount", "Shipping Method", "Created at", "Lineitem quantity", "Lineitem name",
    "Lineitem price", "Lineitem compare at price", "Lineitem sku", "Lineitem requires shipping",
    "Lineitem taxable", "Lineitem fulfillment status", "Billing Name", "Billing Street",
    "Billing City", "Billing Zip", "Billing Province", "Billing Country", "Billing Phone",
    "Shipping Name", "Shipping Street", "Shipping City", "Shipping Zip", "Shipping Province",
    "Shipping Country", "Shipping Phone", "Notes", "Note Attributes", "Cancelled at",
    "Payment Method", "Payment Reference", "Refunded Amount", "Vendor", "Outstanding Balance",
    "Employee", "Location", "Device ID", "Id", "Tags", "Risk Level", "Source",
    "Lineitem discount", "Tax 1 Name", "Tax 1 Value", "Tax 2 Name", "Tax 2 Value", "Tax 3 Name",
    "Tax 3 Value", "Tax 4 Name", "Tax 4 Value", "Tax 5 Name", "Tax 5 Value", "Phone",
    "Receipt Number", "Duties", "Billing Province Name", "Shipping Province Name", "Payment ID",
    "Payment Terms Name", "Next Payment Due At", "Payment References",
]
SHIPROCKET_COLS = [
    "Channel Order ID", "AWB Code", "Courier Company", "Status", "Payment Mode", "Order Total",
    "COD Amount", "Remitted Amount", "Remittance UTR", "Remittance Date", "Forward Freight",
    "RTO Freight", "Weight Discrepancy", "Shipped Date", "RTO Delivered Date",
]
RAZORPAY_COLS = [
    "entity_id", "type", "debit", "credit", "amount", "currency", "fee", "tax", "settled",
    "created_at", "settled_at", "settlement_id", "description", "notes", "payment_id",
    "settlement_utr", "order_id", "order_receipt", "method",
]


def _csv(columns: list[str], rows: list[dict[str, str]], delimiter: str = ",") -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, columns, extrasaction="raise", delimiter=delimiter)
    writer.writeheader()
    for row in rows:
        writer.writerow({column: row.get(column, "") for column in columns})
    return buffer.getvalue()


def shopify_csv(rows: list[dict[str, str]], delimiter: str = ",") -> str:
    return _csv(SHOPIFY_COLS, rows, delimiter)


def shiprocket_csv(rows: list[dict[str, str]]) -> str:
    return _csv(SHIPROCKET_COLS, rows)


def razorpay_csv(rows: list[dict[str, str]]) -> str:
    return _csv(RAZORPAY_COLS, rows)


def shopify_order(
    name: str,
    created_at: str,
    total: str,
    taxes: str,
    *,
    state: str = "MH",
    country: str = "IN",
    lines: list[tuple[str, str, str, int]] | None = None,
    method: str = "Razorpay Secure (UPI, Cards)",
    status: str = "paid",
    shipping: str = "0.00",
    currency: str = "INR",
    **extra: str,
) -> list[dict[str, str]]:
    """Return the export rows of one order. ``lines`` is [(product, price, sku, quantity)].

    ``created_at`` is a date ("2026-12-05") or a full Shopify timestamp. Extra keyword
    arguments use the column name with spaces replaced by underscores, e.g. ``Tax_1_Name``.
    """
    items = lines or [("Cotton Tee", total, "TEE-1", 1)]
    stamp = created_at if " " in created_at else f"{created_at} 11:00:00 +0530"
    base = {
        "Name": name, "Email": "buyer@example.com", "Financial Status": status,
        "Fulfillment Status": "fulfilled", "Currency": currency,
        "Subtotal": str(Decimal(total) - Decimal(shipping)), "Shipping": shipping, "Taxes": taxes,
        "Total": total, "Discount Amount": "0.00", "Created at": stamp, "Shipping Province": state,
        "Billing Province": state, "Shipping Country": country, "Billing Country": country,
        "Payment Method": method, "Refunded Amount": "0.00",
    }
    base.update({key.replace("_", " "): value for key, value in extra.items()})
    rows: list[dict[str, str]] = []
    for index, (product, price, sku, quantity) in enumerate(items):
        item = {
            "Lineitem quantity": str(quantity), "Lineitem name": product, "Lineitem price": price,
            "Lineitem sku": sku, "Lineitem requires shipping": "true", "Lineitem taxable": "true",
            "Lineitem discount": "0.00",
        }
        if index == 0:
            rows.append({**base, **item})
        else:
            rows.append({"Name": name, "Email": "buyer@example.com", "Created at": stamp, **item})
    return rows


def shipment(
    order_name: str,
    total: str,
    *,
    status: str = "Delivered",
    mode: str = "Prepaid",
    cod: str = "0.00",
    shipped: str = "2026-12-05",
    **extra: str,
) -> dict[str, str]:
    row = {
        "Channel Order ID": order_name, "AWB Code": f"AWB{order_name.strip('#')}",
        "Courier Company": "Delhivery", "Status": status, "Payment Mode": mode,
        "Order Total": total, "COD Amount": cod, "Remitted Amount": "0.00",
        "Forward Freight": "0.00", "RTO Freight": "0.00", "Weight Discrepancy": "0.00",
        "Shipped Date": shipped,
    }
    row.update({key.replace("_", " "): value for key, value in extra.items()})
    return row


def payment(
    order_receipt: str,
    amount: str,
    *,
    fee: str = "0.00",
    tax: str = "0.00",
    credit: str | None = None,
    entity_id: str = "",
    settled_at: str = "2026-12-20",
    **extra: str,
) -> dict[str, str]:
    key = order_receipt.strip("#")
    row = {
        "entity_id": entity_id or f"pay_{key}", "type": "payment", "debit": "0.00",
        "credit": credit if credit is not None else amount, "amount": amount, "currency": "INR",
        "fee": fee, "tax": tax, "settled": "1", "settled_at": settled_at,
        "settlement_utr": f"UTR{key}", "order_receipt": order_receipt, "method": "upi",
    }
    row.update(extra)
    return row
