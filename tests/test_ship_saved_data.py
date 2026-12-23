"""A saved entry that cannot be read stops Lemon with a plain message; it is never left out."""

from __future__ import annotations

import unittest

from tests.ship_builders import payment, shipment, shopify_order
from tests.test_ship_return_rules import AMAZON_MTR_HEADER, _amazon_row, _mkt_csv, _ReturnRulesCase


class TestUnreadableSavedData(_ReturnRulesCase):
    def _break(self, table: str, column: str, value: str = '[{"doc_no": 1}]') -> None:
        with self.store._db._write_tx() as conn:
            changed = conn.execute(f"UPDATE {table} SET {column} = ?", (value,)).rowcount  # noqa: S608
        self.assertGreater(changed, 0)

    def _assert_plain_stop(self, response, what: str) -> None:
        self.assertGreaterEqual(response.status_code, 400, response.text)
        error = str(response.json().get("error") or "")
        self.assertIn(f"One saved {what} cannot be read", error)
        self.assertNotIn("validation error", error)

    def test_unreadable_order_is_never_left_out(self) -> None:
        order = shopify_order("#7001", "2026-12-05", "1050.00", "50.00")
        self._save_sales(
            order,
            ship_rows=[shipment("#7001", "1050.00")],
            rzp_rows=[payment("#7001", "1050.00")],
        )
        self._break("sales_orders", "order_json", "{}")
        for path in (
            "/api/v1/workspace/sales/orders?return_period=122026&order_ids=7001",
            "/api/v1/workspace/sales/products?return_period=122026",
        ):
            self._assert_plain_stop(self.client.get(path, headers=self.headers), "order")
        again = self._save_sales(shopify_order("#7002", "2026-12-06", "1050.00", "50.00"))
        self._assert_plain_stop(again, "order")

    def test_unreadable_payment_and_parcel_stop_the_recalculation(self) -> None:
        order = shopify_order("#7001", "2026-12-05", "1050.00", "50.00")
        for table, column, what in (
            ("sales_settlements", "settlement_json", "payment"),
            ("sales_shipments", "shipment_json", "parcel"),
        ):
            with self.subTest(table=table):
                self._save_sales(
                    order,
                    ship_rows=[shipment("#7001", "1050.00")],
                    rzp_rows=[payment("#7001", "1050.00")],
                )
                self._break(table, column, "{}")
                with self.assertRaisesRegex(ValueError, f"One saved {what} cannot be read"):
                    self.store.recalculate_sales_months(["122026"])
                with self.store._db._write_tx() as conn:
                    conn.execute(f"DELETE FROM {table}")  # noqa: S608

    def test_unreadable_marketplace_invoice_blocks_the_return(self) -> None:
        row = _amazon_row(
            invoice="GOOD-1",
            invoice_date="09/12/2026",
            taxable="1000.00",
            cgst="25.00",
            sgst="25.00",
            ship_to="MH",
        )
        saved = self._import_marketplace(
            channel="amazon_in", csv_text=_mkt_csv(AMAZON_MTR_HEADER, [row])
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        self._break("marketplace_sales_runs", "outward_lines_json")
        self._assert_plain_stop(self._prepare("122026"), "marketplace invoice")
        self._break("marketplace_sales_runs", "outward_lines_json", "not json")
        self._assert_plain_stop(self._prepare("122026"), "marketplace month")


if __name__ == "__main__":
    unittest.main()
