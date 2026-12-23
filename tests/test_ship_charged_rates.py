"""One GST rate per product and for shipping, found from what Shopify charged."""

from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal

from src.engine.reconcile_sales import reconcile_d2c_sales, with_charged_rates
from src.engine.sales_products import list_sales_products
from src.ingest.shopify_csv import read_shopify_orders
from src.schema import SKUHsnOverrideRecord
from tests.ship_builders import shopify_csv, shopify_order

TEE = ("Cotton Tee", "1050.00", "TEE-1", 1)
SERUM = ("Face Serum", "1180.00", "SER-1", 1)
GIFT = ("Mystery Gift", "1180.00", "GIFT-1", 1)


def _columns(*pairs: tuple[str, str]) -> dict[str, str]:
    columns: dict[str, str] = {}
    for number, (name, value) in enumerate(pairs, 1):
        columns[f"Tax_{number}_Name"] = name
        columns[f"Tax_{number}_Value"] = value
    return columns


def _orders(total: str, taxes: str, lines, **extra: str):
    rows = shopify_order("#1", "2026-12-05", total, taxes, lines=lines, **extra)
    return read_shopify_orders(shopify_csv(rows))


def _code(sku: str, hsn: str) -> SKUHsnOverrideRecord:
    return SKUHsnOverrideRecord(override_id=f"o-{sku}", company_id="c", sku=sku, hsn_code=hsn)


class TestChargedRates(unittest.TestCase):
    def check(self, orders, expected, overrides=None, notes=()):
        """expected: [(rate, value, GST, code)]; notes: problem codes that must be there."""
        summary = reconcile_d2c_sales(orders, [], [], "MH", sku_overrides=overrides)
        rows = [
            (
                f"{line.gst_rate_pct:f}",
                str(line.taxable_value),
                str(line.cgst + line.sgst + line.igst),
                line.hsn_code,
            )
            for line in summary.outward_lines
        ]
        self.assertEqual(rows, expected)
        usual = {"ORDER_MISSING_SHIPMENT", "PREPAID_UNSETTLED"}
        self.assertEqual({ex.code for ex in summary.exceptions} - usual, set(notes))
        return summary

    def test_shipping_with_its_own_rate(self) -> None:
        # Shopify charges the 18% base rate on shipping even when the product has 5%.
        expected = [("5.00", "1000.00", "50.00", ""), ("18.00", "100.00", "18.00", "996812")]
        for name, extra in (
            ("other state", {"state": "KA", **_columns(("IGST 5%", "50.00"), ("IGST 18%", "18.00"))}),
            (
                "same state",
                _columns(
                    ("CGST 2.5%", "25.00"), ("SGST 2.5%", "25.00"),
                    ("CGST 9%", "9.00"), ("SGST 9%", "9.00"),
                ),
            ),
            ("no tax columns", {}),
        ):
            with self.subTest(name):
                self.check(_orders("1168.00", "68.00", [TEE], shipping="118.00", **extra), expected)

    def test_product_code_and_shipping_rate_raise_no_false_alarm(self) -> None:
        self.check(
            _orders("1168.00", "68.00", [TEE], shipping="118.00"),
            [("5.00", "1000.00", "50.00", "610910"), ("18.00", "100.00", "18.00", "996812")],
            {"TEE-1": _code("TEE-1", "610910")},
        )

    def test_shipping_with_the_rate_of_the_product(self) -> None:
        self.check(
            _orders("1155.00", "55.00", [TEE], shipping="105.00"), [("5.00", "1100.00", "55.00", "")]
        )

    def test_gst_is_added_where_shopify_charged_none_on_shipping(self) -> None:
        # Rs 105 shipping has Rs 5 GST inside. The customer paid Rs 1155 in both cases.
        inclusive = _orders("1155.00", "50.00", [TEE], shipping="105.00")
        net_tee = [("Cotton Tee", "1000.00", "TEE-1", 1)]
        exclusive = _orders("1155.00", "50.00", net_tee, shipping="105.00", Subtotal="1000.00")
        for name, orders in (("prices with GST", inclusive), ("prices without GST", exclusive)):
            with self.subTest(name):
                summary = self.check(
                    orders, [("5.00", "1100.00", "55.00", "")], notes={"SHIPPING_WITHOUT_GST"}
                )
                note = next(ex for ex in summary.exceptions if ex.code == "SHIPPING_WITHOUT_GST")
                self.assertEqual(note.amount_diff, Decimal("5.00"))
                self.assertEqual(
                    sum(row.dr for row in summary.trial_balance),
                    sum(row.cr for row in summary.trial_balance),
                )

    def test_result_does_not_change_when_applied_twice(self) -> None:
        once = with_charged_rates(_orders("1155.00", "50.00", [TEE], shipping="105.00")[0])
        self.assertEqual(once.taxes, Decimal("55.00"))
        self.assertIs(with_charged_rates(once), once)

    def test_usual_rates_of_the_products_explain_one_total(self) -> None:
        self.check(
            _orders("2230.00", "230.00", [TEE, SERUM]),
            [("5.00", "1000.00", "50.00", ""), ("18.00", "1000.00", "180.00", "")],
        )

    def test_tax_columns_name_the_rate_of_an_unknown_product(self) -> None:
        columns = _columns(
            ("CGST 2.5%", "25.00"), ("SGST 2.5%", "25.00"), ("CGST 9%", "90.00"), ("SGST 9%", "90.00")
        )
        self.check(
            _orders("2230.00", "230.00", [TEE, GIFT], **columns),
            [("5.00", "1000.00", "50.00", ""), ("18.00", "1000.00", "180.00", "")],
        )

    def test_a_product_without_code_does_not_borrow_another_code(self) -> None:
        columns = _columns(("IGST 5%", "50.00"), ("IGST 18%", "180.00"))
        self.check(
            _orders("2230.00", "230.00", [TEE, GIFT], state="KA", **columns),
            [("5.00", "1000.00", "50.00", "610910"), ("18.00", "1000.00", "180.00", "")],
            {"TEE-1": _code("TEE-1", "610910")},
        )

    def test_shipping_spread_over_two_rates(self) -> None:
        # Shipping Rs 223 follows the products: Rs 105 at 5% and Rs 118 at 18%.
        columns = _columns(("IGST 5%", "55.00"), ("IGST 18%", "198.00"))
        self.check(
            _orders("2453.00", "253.00", [TEE, GIFT], state="KA", shipping="223.00", **columns),
            [("5.00", "1100.00", "55.00", "610910"), ("18.00", "1100.00", "198.00", "")],
            {"TEE-1": _code("TEE-1", "610910")},
        )

    def test_return_shows_what_was_charged_and_the_wrong_rate_is_flagged(self) -> None:
        # A T-shirt has 5%, but the shop charged 18%.
        self.check(
            _orders("1180.00", "180.00", [("Cotton Tee", "1180.00", "TEE-1", 1)]),
            [("18.00", "1000.00", "180.00", "610910")],
            {"TEE-1": _code("TEE-1", "610910")},
            notes={"TAX_RATE_MISMATCH"},
        )

    def test_order_without_gst_is_shown_at_zero_and_flagged(self) -> None:
        self.check(
            _orders("1050.00", "0.00", [TEE]),
            [("0.00", "1050.00", "0.00", "610910")],
            {"TEE-1": _code("TEE-1", "610910")},
            notes={"ZERO_TAX_ON_TAXABLE_GOODS"},
        )

    def test_unexplained_gst_waits_for_the_founder(self) -> None:
        for name, orders in (
            ("other GST", _orders("2230.00", "200.00", [TEE, SERUM])),
            ("unknown product", _orders("2230.00", "230.00", [TEE, GIFT])),
            ("columns miss a part", _orders("2230.00", "230.00", [TEE, GIFT], **_columns(("IGST 5%", "50.00")))),
        ):
            with self.subTest(name):
                self.assertIs(with_charged_rates(orders[0]), orders[0])
                self.check(orders, [], notes={"ILLEGAL_GST_RATE_SLAB"})

    def test_row_with_wrong_gst_never_reaches_the_return(self) -> None:
        # The code says 5%, but Rs 60 on Rs 1000 is 6%.
        self.check(
            _orders("1060.00", "60.00", [("Cotton Tee", "1060.00", "TEE-1", 1)]),
            [],
            {"TEE-1": _code("TEE-1", "610910")},
            notes={"ILLEGAL_GST_RATE_SLAB", "TAX_RATE_MISMATCH"},
        )

    def test_refund_of_the_only_product_needs_no_question(self) -> None:
        orders = _orders(
            "1168.00", "68.00", [TEE], shipping="118.00", status="partially_refunded",
            Refunded_Amount="1050.00",
        )
        summary = reconcile_d2c_sales(orders, [], [], "MH", recon_date=date(2026, 12, 31))
        self.assertNotIn("MIXED_RATE_REFUND_SPLIT", {ex.code for ex in summary.exceptions})
        note = summary.credit_notes[0]
        self.assertEqual(
            [(line.gst_rate_pct, line.taxable_value) for line in note.tax_lines],
            [(Decimal("5.00"), Decimal("1000.00"))],
        )

    def test_product_list_shows_only_real_rates(self) -> None:
        def rates(orders):
            products = list_sales_products(orders, None, aato_inr=Decimal("0"))
            return {item.product_key: item.gst_rate_pct for item in products}

        unknown = _orders("2230.00", "230.00", [TEE, GIFT])
        self.assertEqual(rates(unknown), {"TEE-1": Decimal("5.00"), "GIFT-1": None})
        columns = _columns(("IGST 5%", "50.00"), ("IGST 18%", "180.00"))
        named = _orders("2230.00", "230.00", [TEE, GIFT], state="KA", **columns)
        self.assertEqual(rates(named), {"TEE-1": Decimal("5.00"), "GIFT-1": Decimal("18.00")})


if __name__ == "__main__":
    unittest.main()
