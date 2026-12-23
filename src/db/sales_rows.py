"""Save one uploaded order, parcel or payment. Uploads and the sample brand both use this."""

from __future__ import annotations

import sqlite3

from src.schemas import RazorpaySettlement, ShiprocketShipment, ShopifyOrder


def store_sales_order(
    conn: sqlite3.Connection, cid: str, period: str, key: str, order: ShopifyOrder, now: str
) -> None:
    """Save one uploaded order under its month; it leaves any other month."""
    conn.execute(
        "DELETE FROM sales_orders WHERE company_id = ? AND order_key = ? AND return_period != ?",
        (cid, key, period),
    )
    conn.execute(
        """
        INSERT INTO sales_orders (
            company_id, return_period, order_key, order_json, updated_at
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(company_id, return_period, order_key) DO UPDATE SET
            order_json = excluded.order_json,
            updated_at = excluded.updated_at
        """,
        (cid, period, key, order.model_dump_json(), now),
    )


def store_sales_shipment(
    conn: sqlite3.Connection, cid: str, period: str, key: str, shipment: ShiprocketShipment, now: str
) -> None:
    """Save one uploaded parcel under its month; it leaves any other month."""
    conn.execute(
        "DELETE FROM sales_shipments WHERE company_id = ? AND order_key = ? AND return_period != ?",
        (cid, key, period),
    )
    conn.execute(
        """
        INSERT INTO sales_shipments (
            company_id, return_period, order_key, shipment_json, updated_at
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(company_id, return_period, order_key) DO UPDATE SET
            shipment_json = excluded.shipment_json,
            updated_at = excluded.updated_at
        """,
        (cid, period, key, shipment.model_dump_json(), now),
    )


def store_sales_settlement(
    conn: sqlite3.Connection, cid: str, period: str, key: str, settlement: RazorpaySettlement, now: str
) -> None:
    """Save one uploaded payment under its month; it leaves any other month."""
    conn.execute(
        "DELETE FROM sales_settlements WHERE company_id = ? AND entity_key = ? AND return_period != ?",
        (cid, key, period),
    )
    conn.execute(
        """
        INSERT INTO sales_settlements (
            company_id, return_period, entity_key, settlement_json, updated_at
        ) VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(company_id, return_period, entity_key) DO UPDATE SET
            settlement_json = excluded.settlement_json,
            updated_at = excluded.updated_at
        """,
        (cid, period, key, settlement.model_dump_json(), now),
    )
