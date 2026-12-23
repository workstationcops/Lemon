"""Every sales problem can be finished inside Lemon: refunds, products sold without GST,
"GST is due" answers, the To-Do cards behind them and absurd numbers in files.

Buyer in Karnataka, seller in Maharashtra, so every amount of GST is IGST.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.reconcile_sales import (
    _credit_note_lines_for_parts,
    reconcile_d2c_sales,
    refund_parts,
    with_charged_rates,
)
from src.ingest.shopify_csv import read_shopify_orders
from src.schema import ShopifyOrder, ShopifyOrderLine
from tests.ship_builders import (
    payment,
    razorpay_csv,
    shipment,
    shiprocket_csv,
    shopify_csv,
    shopify_order,
)

TEE = ("Cotton Tee", "1050.00", "TEE-1", 1)
TEE_BLACK = ("Cotton Tee black", "1050.00", "TEE-2", 1)
SERUM = ("Face Serum", "1180.00", "SER-1", 1)
CAP = ("Cap", "525.00", "CAP-1", 1)
BOOK = ("Story book", "500.00", "BOOK-1", 1)
SHIP = "118.00"


def _columns(*pairs: tuple[str, str]) -> dict[str, str]:
    columns: dict[str, str] = {}
    for number, (name, value) in enumerate(pairs, 1):
        columns[f"Tax_{number}_Name"] = name
        columns[f"Tax_{number}_Value"] = value
    return columns


def _igst(five: str = "", eighteen: str = "") -> dict[str, str]:
    pairs = [(f"IGST {rate}%", value) for rate, value in (("5", five), ("18", eighteen)) if value]
    return _columns(*pairs)


def _rows(total: str, taxes: str, lines: list[tuple[str, str, str, int]], name: str = "#1", **extra: str):
    extra.setdefault("state", "KA")
    return shopify_order(name, "2026-12-03", total, taxes, lines=lines, **extra)


def _untaxed(rows: list[dict[str, str]], title: str) -> list[dict[str, str]]:
    for row in rows:
        if row["Lineitem name"] == title:
            row["Lineitem taxable"] = "false"
    return rows


def _lines(tax_lines: Any) -> list[tuple[str, str, str]]:
    """[(rate, value, GST)] of credit note lines or return rows."""
    return [
        (
            f"{Decimal(str(line['gst_rate_pct'])):.0f}",
            str(line["taxable_value"]),
            str(Decimal(str(line["cgst"])) + Decimal(str(line["sgst"])) + Decimal(str(line["igst"]))),
        )
        for line in tax_lines
    ]


class _Api(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "answers.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.headers = {"X-Lemon-CSRF": token}
        response = self.client.post(
            "/api/v1/workspace/profile",
            json={
                "brand_name": "Lemon Test Brand",
                "brand_gstin": "27AABCL1234C1Z4",
                "brand_state": "MH",
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200, response.text)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def post(self, path: str, body: dict[str, Any]):
        return self.client.post(path, json=body, headers=self.headers)

    def save(self, rows: list[dict[str, str]], **files: str) -> dict[str, Any]:
        response = self.post(
            "/api/v1/workspace/sales/save",
            {
                "seller_state": "MH",
                "shopify_csv": shopify_csv(rows),
                "recon_date": "2026-12-31",
                "return_period": "122026",
                **files,
            },
        )
        self.assertIn(response.status_code, (200, 422), response.text)
        return response.json()

    def code(self, sku: str, hsn: str, rate: str = "") -> None:
        body = {"sku": sku, "hsn_code": hsn}
        if rate:
            body["custom_gst_rate"] = rate
        response = self.post("/api/v1/hsn/overrides", body)
        self.assertEqual(response.status_code, 200, response.text)

    def fix(self, order_id: str = "#1", **answer: Any):
        return self.post(
            "/api/v1/workspace/sales/order-fixes", {"fixes": [{"order_id": order_id, **answer}]}
        )

    def month(self) -> dict[str, Any]:
        response = self.post("/api/v1/filing/prepare/122026", {"as_of_date": "2027-01-05"})
        return response.json()

    def summary(self):
        """The month as Lemon saved it, after every answer."""
        saved = self.store.get_latest_sales_summary(return_period="122026")
        assert saved is not None
        return saved[0]

    def return_rows(self) -> list[tuple[str, str, str]]:
        return [
            (
                f"{line.gst_rate_pct:.0f}",
                str(line.taxable_value),
                str(line.cgst + line.sgst + line.igst),
            )
            for line in self.summary().outward_lines
        ]

    def codes(self) -> set[str]:
        usual = {"ORDER_MISSING_SHIPMENT", "PREPAID_UNSETTLED"}
        return {problem.code for problem in self.summary().exceptions} - usual

    def assert_balanced(self) -> None:
        balance = self.summary().trial_balance
        self.assertEqual(sum(row.dr for row in balance), sum(row.cr for row in balance))

    def cards(self) -> dict[str, dict[str, Any]]:
        items = self.client.get("/api/v1/founder/inbox").json()["items"]
        return {item["id"]: item for item in items if item["id"].startswith("sales-")}

    def orders(self) -> list[dict[str, Any]]:
        response = self.client.get(
            "/api/v1/workspace/sales/orders", params={"return_period": "122026", "order_ids": "#1"}
        )
        return response.json()["orders"]


class TestRefundIsTakenBackAtTheRightRate(unittest.TestCase):
    """Goal 1: the refunded parts decide the GST that is taken back."""

    TWO_TEES = [TEE, TEE_BLACK]
    THREE = [TEE, SERUM, CAP]

    def refund(
        self,
        total: str,
        taxes: str,
        lines: list[tuple[str, str, str, int]],
        refunded: str,
        columns: dict[str, str],
        shipping: str = SHIP,
        refund_item: str = "",
    ):
        rows = _rows(
            total, taxes, lines, shipping=shipping, status="partially_refunded",
            Refunded_Amount=refunded, **columns,
        )
        orders = read_shopify_orders(shopify_csv(rows))
        if refund_item:
            orders = [orders[0].model_copy(update={"refund_item": refund_item})]
        summary = reconcile_d2c_sales(orders, [], [], "MH", recon_date=date(2026, 12, 31))
        note = summary.credit_notes[0]
        self.assertEqual(
            sum(line.taxable_value + line.cgst + line.sgst + line.igst for line in note.tax_lines),
            Decimal(refunded),
        )
        self.assertEqual(
            sum(row.dr for row in summary.trial_balance),
            sum(row.cr for row in summary.trial_balance),
        )
        return summary, note

    def check(self, note, expected: list[tuple[str, str, str]]) -> None:
        self.assertEqual(_lines([line.model_dump() for line in note.tax_lines]), expected)

    def asked(self, summary) -> str:
        texts = [
            problem.narration
            for problem in summary.exceptions
            if problem.code == "MIXED_RATE_REFUND_SPLIT"
        ]
        return texts[0] if texts else ""

    def two_tees(self, refunded: str):
        return self.refund("2218.00", "118.00", self.TWO_TEES, refunded, _igst("100.00", "18.00"))

    def test_goods_refunded_and_shipping_kept(self) -> None:
        summary, note = self.two_tees("2100.00")
        self.check(note, [("5", "2000.00", "100.00")])
        self.assertEqual(note.quantity, Decimal("2.00"))
        self.assertEqual(self.asked(summary), "")

    def test_one_tee_without_and_with_shipping(self) -> None:
        summary, note = self.two_tees("1050.00")
        self.check(note, [("5", "1000.00", "50.00")])
        self.assertEqual(note.quantity, Decimal("1.00"))
        self.assertEqual(self.asked(summary), "")
        summary, note = self.two_tees("1168.00")
        self.check(note, [("5", "1000.00", "50.00"), ("18", "100.00", "18.00")])
        self.assertEqual([line.hsn_code for line in note.tax_lines], ["", "996812"])
        self.assertEqual(self.asked(summary), "")

    def test_small_refund_belongs_to_the_products(self) -> None:
        summary, note = self.two_tees("500.00")
        self.check(note, [("5", "476.19", "23.81")])
        self.assertEqual(self.asked(summary), "")

    def test_exactly_the_shipping_fee_is_shipping(self) -> None:
        for name, result in (
            ("one rate of products", self.two_tees("118.00")),
            ("two rates of products", self.three("118.00")),
        ):
            with self.subTest(name):
                summary, note = result
                self.check(note, [("18", "100.00", "18.00")])
                self.assertEqual(self.asked(summary), "")
        summary, note = self.refund(
            "1117.00", "65.57", [("Cotton Tee", "999.00", "TEE-1", 1)], "118.00",
            _igst("47.57", "18.00"),
        )
        self.check(note, [("18", "100.00", "18.00")])

    def test_a_product_at_the_price_of_shipping_is_not_guessed(self) -> None:
        sticker = ("Sticker", "118.00", "STICK-1", 1)
        # Either the sticker (5%) or the shipping (18%): one rate of products, so the products.
        summary, note = self.refund(
            "1286.00", "73.62", [TEE, sticker], "118.00", _igst("55.62", "18.00")
        )
        self.check(note, [("5", "112.38", "5.62")])
        # With products of two rates the founder is asked.
        summary, _note = self.refund(
            "2466.00", "253.62", [TEE, sticker, SERUM], "118.00", _igst("55.62", "198.00")
        )
        self.assertIn("items at 5% and 18% GST", self.asked(summary))

    def test_a_part_without_an_invoice_row_loses_nothing(self) -> None:
        rows = _rows(
            "2218.00", "118.00", self.TWO_TEES, shipping=SHIP, **_igst("100.00", "18.00")
        )
        orders = read_shopify_orders(shopify_csv(rows))
        summary = reconcile_d2c_sales(orders, [], [], "MH", recon_date=date(2026, 12, 31))
        invoice = list(summary.outward_lines)
        rated = with_charged_rates(orders[0])
        parts = refund_parts(rated, Decimal("1168.00"))
        assert parts is not None

        def note(invoice_rows):
            return _credit_note_lines_for_parts(
                rated, parts, invoice_rows, None, supply_is_intra=False
            )

        self.assertEqual(len(note(invoice)), 2)
        for missing in ("", "996812"):
            with self.subTest(missing=missing):
                self.assertEqual(note([row for row in invoice if row.hsn_code != missing]), [])

    def test_more_than_the_products_is_shipping(self) -> None:
        summary, note = self.two_tees("2150.00")
        self.check(note, [("5", "2000.00", "100.00"), ("18", "42.37", "7.63")])
        self.assertEqual(self.asked(summary), "")

    def three(self, refunded: str):
        return self.refund("2873.00", "273.00", self.THREE, refunded, _igst("75.00", "198.00"))

    def test_whole_pieces_of_two_rates(self) -> None:
        summary, note = self.three("2230.00")
        self.check(note, [("5", "1000.00", "50.00"), ("18", "1000.00", "180.00")])
        self.assertEqual([line.quantity for line in note.tax_lines], [Decimal("1.00"), Decimal("1.00")])
        self.assertEqual(self.asked(summary), "")

    def test_amount_that_fits_no_part_is_asked(self) -> None:
        summary, _note = self.three("600.00")
        self.assertIn("items at 5% and 18% GST", self.asked(summary))

    def test_two_possible_answers_are_asked(self) -> None:
        summary, _note = self.refund(
            "1000.00", "100.08",
            [("A", "500.00", "A", 1), ("B", "500.00", "B", 1)],
            "500.00", _igst("23.81", "76.27"), shipping="0.00",
        )
        self.assertIn("items at 5% and 18% GST", self.asked(summary))

    def test_one_of_three_pieces(self) -> None:
        summary, note = self.refund(
            "4448.00", "348.00", [("Cotton Tee", "1050.00", "TEE-1", 3), SERUM],
            "1050.00", _igst("150.00", "198.00"),
        )
        self.check(note, [("5", "1000.00", "50.00")])
        self.assertEqual(note.quantity, Decimal("1.00"))
        self.assertEqual(self.asked(summary), "")

    def test_the_named_product_and_the_rest_is_shipping(self) -> None:
        summary, note = self.refund(
            "3398.00", "298.00", [TEE, TEE_BLACK, SERUM], "1168.00",
            _igst("100.00", "198.00"), refund_item="TEE-1",
        )
        self.check(note, [("5", "1000.00", "50.00"), ("18", "100.00", "18.00")])
        # The shipping sits in the serum's row: no serum came back.
        self.assertEqual([line.quantity for line in note.tax_lines], [Decimal("1.00"), Decimal("0.00")])
        self.assertEqual(self.asked(summary), "")

    def test_everything_asked_to_spread_stays_spread(self) -> None:
        summary, note = self.refund(
            "2218.00", "118.00", self.TWO_TEES, "2100.00", _igst("100.00", "18.00"),
            refund_item="*",
        )
        self.check(note, [("5", "1893.60", "94.68"), ("18", "94.68", "17.04")])
        self.assertEqual(self.asked(summary), "")

    def test_prices_before_gst(self) -> None:
        net = [("Cotton Tee", "1000.00", "TEE-1", 1), ("Cotton Tee black", "1000.00", "TEE-2", 1)]
        rows = _rows(
            "2218.00", "118.00", net, shipping="100.00", status="partially_refunded",
            Refunded_Amount="1168.00", Subtotal="2000.00", **_igst("100.00", "18.00"),
        )
        summary = reconcile_d2c_sales(
            read_shopify_orders(shopify_csv(rows)), [], [], "MH", recon_date=date(2026, 12, 31)
        )
        note = summary.credit_notes[0]
        self.check(note, [("5", "1000.00", "50.00"), ("18", "100.00", "18.00")])


class TestRefundAnswerAndReturn(_Api):
    def two_tees(self) -> dict[str, Any]:
        return self.save(
            _rows(
                "2218.00", "118.00", [TEE, TEE_BLACK], shipping=SHIP, status="partially_refunded",
                Refunded_Amount="2100.00", **_igst("100.00", "18.00"),
            )
        )

    def test_return_keeps_the_gst_on_shipping(self) -> None:
        self.two_tees()
        supplies = self.month()["gstr3b_payload"]["sup_details"]["osup_det"]
        self.assertEqual(Decimal(str(supplies["iamt"])), Decimal("18.00"))
        self.assertEqual(Decimal(str(supplies["txval"])), Decimal("100.00"))

    def test_one_tee_is_too_small_for_the_refund(self) -> None:
        self.two_tees()
        response = self.fix(refund_item="TEE-1")
        self.assertEqual(response.status_code, 422)
        self.assertIn("refund Rs 2100.00 is larger", response.json()["error"])

    def test_item_and_shipping_is_accepted(self) -> None:
        self.save(
            _rows(
                "3398.00", "298.00", [TEE, TEE_BLACK, SERUM], shipping=SHIP,
                status="partially_refunded", Refunded_Amount="1168.00", **_igst("100.00", "198.00"),
            )
        )
        response = self.fix(refund_item="TEE-1")
        self.assertEqual(response.status_code, 200, response.text)
        note = self.summary().credit_notes[0]
        self.assertEqual(
            _lines([line.model_dump() for line in note.tax_lines]),
            [("5", "1000.00", "50.00"), ("18", "100.00", "18.00")],
        )

    def test_named_product_decides_which_one_has_18_percent(self) -> None:
        rows = _rows(
            "2230.00", "230.00",
            [("Widget Alpha", "1000.00", "ALPHA", 1), ("Widget Beta", "1000.00", "BETA", 1)],
            status="partially_refunded", Refunded_Amount="1180.00", Subtotal="2000.00",
            **_columns(("IGST 18%", "180.00"), ("IGST 5%", "50.00")),
        )
        self.save(rows)
        response = self.fix(refund_item="ALPHA")
        self.assertEqual(response.status_code, 200, response.text)
        note = self.summary().credit_notes[0]
        self.assertEqual(
            _lines([line.model_dump() for line in note.tax_lines]), [("18", "1000.00", "180.00")]
        )


class TestProductsSoldWithoutGst(_Api):
    """Goal 2: one product without GST does not throw the order out of the return."""

    def tee_and_book(self, **extra: str) -> list[dict[str, str]]:
        return _rows("1550.00", "50.00", [TEE, BOOK], **_igst("50.00"), **extra)

    def test_taxable_column_is_read(self) -> None:
        rows = _rows("1550.00", "50.00", [TEE, BOOK, CAP])
        for row, value in zip(rows, ("TRUE", "False", "yes"), strict=True):
            row["Lineitem taxable"] = value
        order = read_shopify_orders(shopify_csv(rows))[0]
        self.assertEqual([line.taxable for line in order.lines], [True, False, None])

    def test_old_saved_orders_still_load(self) -> None:
        line = ShopifyOrderLine.model_validate_json('{"sku": "A", "title": "A"}')
        self.assertIsNone(line.taxable)
        order = ShopifyOrder.model_validate_json('{"order_id": "#1", "order_date": "2026-12-03"}')
        self.assertFalse(order.gst_in_price)

    def test_book_becomes_nil_rated_and_is_asked_about(self) -> None:
        expected = [("0", "500.00", "0.00"), ("5", "1000.00", "50.00")]
        for name, rows in (
            ("tax columns", self.tee_and_book()),
            ("only a total", _rows("1550.00", "50.00", [TEE, BOOK])),
            ("not taxable", _untaxed(self.tee_and_book(), "Story book")),
        ):
            with self.subTest(name):
                self.save(rows, replace_old_months=True)
                self.assertEqual(self.return_rows(), expected)
                problems = {p.code: p for p in self.summary().exceptions}
                asked = problems["ZERO_TAX_ON_TAXABLE_GOODS"]
                self.assertEqual(asked.amount_diff, Decimal("500.00"))
                self.assertEqual(
                    asked.narration,
                    'Order #1: "Story book" was sold without GST. Say if it is really tax free. '
                    "If not, GST is due on it.",
                )
                self.assertNotIn("TAX_RATE_MISMATCH", problems)

    def test_tax_free_answer_keeps_the_taxed_product(self) -> None:
        self.save(self.tee_and_book())
        response = self.fix(zero_gst_confirmed=True)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.return_rows(), [("0", "500.00", "0.00"), ("5", "1000.00", "50.00")])
        self.assertEqual(self.codes(), set())
        rates = {
            item["product_key"]: item["gst_rate_pct"]
            for item in self.client.get("/api/v1/workspace/sales/products").json()["products"]
        }
        self.assertEqual(rates["TEE-1"], "5.00")

    def test_known_zero_rate_needs_no_question(self) -> None:
        self.code("BOOK-1", "49019900", "0")
        self.save(self.tee_and_book())
        self.assertEqual(self.return_rows(), [("0", "500.00", "0.00"), ("5", "1000.00", "50.00")])
        self.assertEqual(self.codes(), set())

    def test_known_rate_names_the_gst_inside_the_price(self) -> None:
        self.code("SER-1", "33049990")
        rows = _untaxed(
            _rows("2230.00", "50.00", [TEE, SERUM], **_igst("50.00")), "Face Serum"
        )
        self.save(rows)
        problem = next(p for p in self.summary().exceptions if p.code == "ZERO_TAX_ON_TAXABLE_GOODS")
        self.assertEqual(problem.amount_diff, Decimal("180.00"))

    def test_prices_before_gst(self) -> None:
        net_tee = ("Cotton Tee", "1050.00", "TEE-1", 1)
        rows = _untaxed(
            _rows(
                "2282.50", "52.50", [net_tee, SERUM], Subtotal="2230.00", **_igst("52.50")
            ),
            "Face Serum",
        )
        self.save(rows)
        self.assertEqual(self.return_rows(), [("0", "1180.00", "0.00"), ("5", "1050.00", "52.50")])


class TestGstIsDue(_Api):
    """Goal 3: the missing GST was part of the price the customer paid."""

    def due(self):
        response = self.fix(gst_in_price=True)
        self.assertEqual(response.status_code, 200, response.text)
        return response

    def assert_done(self, rows: list[tuple[str, str, str]], total: str) -> None:
        self.assertEqual(self.return_rows(), rows)
        self.assertEqual(self.codes(), set())
        self.assert_balanced()
        self.assertEqual(self.summary().gross_sales_total, Decimal(total))

    def test_order_without_any_gst(self) -> None:
        self.code("SER-1", "33049990")
        self.save(_rows("1180.00", "0.00", [SERUM]))
        self.due()
        self.assert_done([("18", "1000.00", "180.00")], "1180.00")

    def test_shipping_takes_the_rate_of_the_main_product(self) -> None:
        self.code("SER-1", "33049990")
        self.save(_rows("1298.00", "0.00", [SERUM], shipping=SHIP))
        self.due()
        self.assert_done([("18", "1100.00", "198.00")], "1298.00")

    def test_charged_a_lower_rate(self) -> None:
        self.code("TEE-1", "61091000")
        self.save(_rows("2999.00", "142.81", [("Cotton Tee", "2999.00", "TEE-1", 1)]))
        self.assertIn("TAX_RATE_MISMATCH", self.codes())
        self.due()
        self.assert_done([("18", "2541.53", "457.47")], "2999.00")

    def test_tee_and_story_book_with_the_founders_own_rate(self) -> None:
        self.code("BOOK-1", "49019900", "0.18")
        self.save(_rows("1550.00", "50.00", [TEE, BOOK], **_igst("50.00")))
        self.due()
        self.assert_done([("5", "1000.00", "50.00"), ("18", "423.73", "76.27")], "1550.00")

    def test_prices_before_gst(self) -> None:
        self.code("SER-1", "33049990")
        net_tee = ("Cotton Tee", "1050.00", "TEE-1", 1)
        self.save(
            _untaxed(
                _rows("2282.50", "52.50", [net_tee, SERUM], Subtotal="2230.00", **_igst("52.50")),
                "Face Serum",
            )
        )
        self.due()
        self.assert_done([("5", "1050.00", "52.50"), ("18", "1000.00", "180.00")], "2282.50")

    def test_prices_before_gst_charged_a_lower_rate(self) -> None:
        # Paid 3,148.95; at 18% that is 2,668.60 plus 480.35.
        self.code("TEE-1", "61091000")
        net_tee = ("Cotton Tee", "2999.00", "TEE-1", 1)
        self.save(
            _rows("3148.95", "149.95", [net_tee], Subtotal="2999.00", **_igst("149.95"))
        )
        self.due()
        self.assert_done([("18", "2668.60", "480.35")], "3148.95")

    def test_gst_on_shipping_is_not_reported_as_missing(self) -> None:
        self.code("SER-1", "33049990")
        self.save(_rows("1298.00", "0.00", [SERUM], shipping=SHIP))
        self.due()
        self.assertNotIn("SHIPPING_WITHOUT_GST", self.codes())

    def test_applying_twice_changes_nothing(self) -> None:
        orders = read_shopify_orders(shopify_csv(_rows("1180.00", "0.00", [("Face Serum", "1180.00", "SER-1", 1)])))
        answered = orders[0].model_copy(update={"gst_in_price": True})
        once = with_charged_rates(answered)
        self.assertEqual(once, answered)  # Lemon does not know the rate, so nothing changes.

    def test_refused_while_the_rate_is_unknown(self) -> None:
        self.save(_rows("1550.00", "50.00", [TEE, BOOK], **_igst("50.00")))
        response = self.fix(gst_in_price=True)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()["error"],
            'Order #1: Lemon does not know the GST rate of "Story book" yet. '
            "Save its tax code and GST rate first.",
        )
        self.assertEqual(self.client.get("/api/v1/workspace/sales/order-fixes").json()["fixes"], [])

    def test_the_two_answers_exclude_each_other(self) -> None:
        self.code("SER-1", "33049990")
        self.save(_rows("1180.00", "0.00", [SERUM]))
        both = self.fix(gst_in_price=True, zero_gst_confirmed=True)
        self.assertEqual(both.status_code, 422)

        def saved() -> tuple[bool, bool]:
            fix = self.client.get("/api/v1/workspace/sales/order-fixes").json()["fixes"][0]
            return fix["zero_gst_confirmed"], fix["gst_in_price"]

        self.assertEqual(self.fix(zero_gst_confirmed=True).status_code, 200)
        self.assertEqual(saved(), (True, False))
        self.assertEqual(self.return_rows(), [("0", "1180.00", "0.00")])
        self.due()
        self.assertEqual(saved(), (False, True))
        self.assertEqual(self.fix(zero_gst_confirmed=True).status_code, 200)
        self.assertEqual(saved(), (True, False))
        self.assertEqual(self.fix(clear=True).status_code, 200)
        self.assertEqual(self.return_rows(), [("0", "1180.00", "0.00")])
        self.assertIn("ZERO_TAX_ON_TAXABLE_GOODS", self.codes())

    def test_outside_india_nothing_is_added(self) -> None:
        order = read_shopify_orders(
            shopify_csv(_rows("1180.00", "0.00", [SERUM], country="US", state=""))
        )[0].model_copy(update={"gst_in_price": True})
        self.assertEqual(with_charged_rates(order).taxes, Decimal("0.00"))

    def test_charged_more_stays(self) -> None:
        self.code("TEE-1", "61091000")
        self.save(_rows("1180.00", "180.00", [("Cotton Tee", "1180.00", "TEE-1", 1)], **_igst("", "180.00")))
        self.due()
        self.assertEqual(self.return_rows(), [("18", "1000.00", "180.00")])


class TestCardsAndFormFacts(_Api):
    """Goal 4."""

    def test_card_for_too_little_gst(self) -> None:
        self.code("TEE-1", "61091000")
        self.save(_rows("2999.00", "142.81", [("Cotton Tee", "2999.00", "TEE-1", 1)]))
        card = self.cards()["sales-gst_too_low-122026"]
        self.assertEqual(card["title"], "Order #1 was charged too little GST")
        self.assertEqual(card["action_kind"], "fix_orders")
        self.assertEqual(card["action_label"], "Check these orders")
        self.assertEqual(card["action_payload"]["fix"], "gst_too_low")
        self.assertEqual(card["action_payload"]["code"], "TAX_RATE_MISMATCH")
        self.assertEqual(
            card["plain_reason"],
            "Order #1 was charged Rs 142.81 GST, but Rs 457.47 is due at the rate of its "
            "products. Rs 314.66 is missing.",
        )
        item = self.orders()[0]["item_options"][0]
        self.assertEqual((item["charged_rate_pct"], item["known_rate_pct"]), ("5", "18"))

    def test_card_for_too_much_gst(self) -> None:
        self.code("TEE-1", "61091000")
        self.save(_rows("1180.00", "180.00", [("Cotton Tee", "1180.00", "TEE-1", 1)]))
        cards = self.cards()
        self.assertNotIn("sales-gst_too_low-122026", cards)
        card = cards["sales-gst_too_high-122026"]
        self.assertEqual(card["title"], "Order #1 was charged too much GST")
        self.assertEqual(
            (card["action_kind"], card["action_label"], card["action_payload"]["fix"]),
            ("fix_orders", "Check these orders", "gst_too_high"),
        )
        self.assertEqual(card["action_payload"]["code"], "TAX_RATE_MISMATCH")
        self.assertEqual(
            card["plain_reason"],
            "Order #1 was charged Rs 180.00 GST, but only Rs 56.19 was due. "
            "You must pay all the GST you collected.",
        )

    def test_sentences_of_an_order_without_gst(self) -> None:
        self.save(_rows("1180.00", "0.00", [SERUM]))
        self.assertEqual(
            self.cards()["sales-zero_gst-122026"]["plain_reason"],
            "Order #1 (Rs 1180.00) was sold without GST. Say if the products are really tax free.",
        )
        item = self.orders()[0]["item_options"][0]
        self.assertEqual((item["charged_rate_pct"], item["known_rate_pct"]), ("0", None))
        self.code("SER-1", "33049990")
        self.assertEqual(
            self.cards()["sales-zero_gst-122026"]["plain_reason"],
            "Order #1 (Rs 1180.00) was sold without GST, but Rs 180.00 GST is due on it. "
            "Say if the products are really tax free.",
        )
        item = self.orders()[0]["item_options"][0]
        self.assertEqual((item["charged_rate_pct"], item["known_rate_pct"]), ("0", "18"))

    def test_refund_missing_in_the_payment_file(self) -> None:
        rows = _rows(
            "1050.00", "50.00", [TEE], status="partially_refunded", Refunded_Amount="500.00"
        )
        self.save(
            rows,
            razorpay_csv=razorpay_csv([payment("#1", "1050.00")]),
            shiprocket_csv=shiprocket_csv([shipment("#1", "1050.00")]),
        )
        card = self.cards()["sales-prepaid_rto_refund_pending-122026"]
        self.assertEqual(card["title"], "The refund of order #1 is not in your payment file yet")
        self.assertEqual(
            card["plain_reason"],
            "The customer of order #1 gets Rs 500.00 back, but your Razorpay file does not show "
            "that refund yet. This does not change your GST.",
        )


class TestChargedTooMuch(_Api):
    """Goal 7: the tax code is right and the founder pays what was charged."""

    CARD = "sales-gst_too_high-122026"

    def upload(self, total: str, taxes: str) -> None:
        self.code("TEE-1", "61091000")
        self.save(_rows(total, taxes, [("Cotton Tee", total, "TEE-1", 1)]))

    def answer(self, **body: Any) -> None:
        response = self.fix(**body)
        self.assertEqual(response.status_code, 200, response.text)

    def test_confirming_finishes_the_month_and_changes_no_figure(self) -> None:
        self.upload("1180.00", "180.00")
        self.assertIn(self.CARD, self.cards())
        self.assertEqual(self.month()["safe_end_state"], "needs_review")
        rows = [("18", "1000.00", "180.00")]
        self.assertEqual(self.return_rows(), rows)

        self.answer(charged_gst_confirmed=True)
        self.assertNotIn(self.CARD, self.cards())
        self.assertEqual(self.month()["safe_end_state"], "auto_verified")
        self.assertEqual(self.return_rows(), rows)
        self.assert_balanced()

        self.answer(clear=True)
        self.assertIn(self.CARD, self.cards())
        self.assertEqual(self.month()["safe_end_state"], "needs_review")

    def test_old_rate_confirmed_raises_no_second_question(self) -> None:
        self.upload("1120.00", "120.00")
        self.answer(charged_gst_confirmed=True)
        self.assertEqual(self.codes(), set())
        self.assertEqual(self.month()["safe_end_state"], "auto_verified")

    def test_too_little_gst_is_still_reported(self) -> None:
        self.code("TEE-1", "61091000")
        self.save(_rows("2999.00", "142.81", [("Cotton Tee", "2999.00", "TEE-1", 1)]))
        self.answer(charged_gst_confirmed=True)
        self.assertIn("sales-gst_too_low-122026", self.cards())
        self.assertEqual(self.return_rows(), [("5", "2856.19", "142.81")])


class TestFormTexts(unittest.TestCase):
    """Goal 4: what the founder reads in the two forms."""

    def test_texts(self) -> None:
        frontend = Path(__file__).resolve().parents[1] / "frontend" / "src"
        form = " ".join(
            (frontend / "components" / "OrderFixForm.tsx").read_text("utf-8").split()
        )
        for text in (
            "Is GST due on these products?",
            "No, they are tax free",
            "Yes, it is part of the price",
            "One answer for all these orders",
            "Yes, the missing GST is due. Take it out of the price the customer paid.",
            "Is the tax code wrong? Then correct it under Product tax codes instead.",
            "sold without GST",
            "% charged, ${known}% is right",
            "If GST was forgotten, it is still due. Lemon then counts it as part of the price "
            "the customer paid. Turn on tax for these products in Shopify, so it does not "
            "happen again.",
        ):
            self.assertIn(text, form)
        self.assertNotIn("export the orders again", form)
        for text in (
            "The tax code is right. I pay all the GST I charged.",
            "Yes for all these orders",
            "Is the tax code wrong? Then correct it under Product tax codes instead. Correct the "
            "tax in Shopify too, so that new orders are charged the right GST.",
        ):
            self.assertIn(text, form)
        page = (frontend / "pages" / "TodoInboxPage.tsx").read_text("utf-8")
        self.assertIn("'gst_too_low',", page)
        self.assertIn("'gst_too_high',", page)


class TestAbsurdNumbers(_Api):
    """Goal 6: the cell is named and nothing is saved."""

    def refused(self, column: str, value: str, **files: str) -> None:
        body = {"seller_state": "MH", "recon_date": "2026-12-31", "return_period": "122026"}
        body.update({"shopify_csv": shopify_csv(_rows("1050.00", "50.00", [TEE])), **files})
        response = self.post("/api/v1/workspace/sales/save", body)
        self.assertEqual(response.status_code, 422, response.text)
        data = response.json()
        self.assertEqual(data["column"], column)
        self.assertIsInstance(data["row"], int)
        self.assertIn(f"'{value}' in the column '{column}' is too large.", data["error"])
        self.assertIn("Fix it or export the file again.", data["error"])

    def test_shopify_cells(self) -> None:
        for column, value in (
            ("Total", "9" * 30),
            ("Total", "1e400"),
            ("Taxes", "1e30"),
            ("Shipping", "1000000000000"),
            ("Refunded Amount", "1e28"),
            ("Lineitem quantity", "1e28"),
            ("Lineitem price", "1e999999999"),
            ("Tax 1 Value", "1e40"),
        ):
            with self.subTest(column=column, value=value):
                rows = _rows("1050.00", "50.00", [TEE], Tax_1_Name="IGST 5%", Tax_1_Value="50.00")
                rows[0][column] = value
                self.refused(column, value, shopify_csv=shopify_csv(rows))

    def test_quantity_times_price(self) -> None:
        rows = _rows("1050.00", "50.00", [TEE])
        rows[0]["Lineitem quantity"] = "100000000"
        rows[0]["Lineitem price"] = "100000000"
        self.refused("Lineitem price", "100000000", shopify_csv=shopify_csv(rows))

    def test_payment_and_courier_cells(self) -> None:
        paid = payment("#1", "1050.00")
        paid["amount"] = "9" * 30
        self.refused("Amount", "9" * 30, razorpay_csv=razorpay_csv([paid]))
        sent = shipment("#1", "1050.00")
        sent["Forward Freight"] = "1e400"
        self.refused("Forward Freight", "1e400", shiprocket_csv=shiprocket_csv([sent]))

    def test_absurd_tax_percentage_is_unknown(self) -> None:
        rows = _rows("1050.00", "50.00", [TEE], **_columns(("IGST " + "9" * 29 + "%", "50.00")))
        order = read_shopify_orders(shopify_csv(rows))[0]
        self.assertIsNone(order.tax_lines[0].rate_pct)
        self.save(rows)

    def marketplace(self, channel: str, tax_csv: str, settlement_csv: str = "") -> str:
        response = self.post(
            "/api/v1/multichannel/import-csv",
            {
                "channel": channel,
                "tax_report_csv": tax_csv,
                "settlement_csv": settlement_csv,
                "brand_name": "Lemon Test Brand",
            },
        )
        self.assertEqual(response.status_code, 422, response.text)
        return response.json()["result"]["plain_english_summary"]

    def test_marketplace_cells(self) -> None:
        amazon = (
            "Invoice Number,Invoice Date,Transaction Type,Order Id,Quantity,Tax Exclusive Gross,"
            "Total Tax Amount,Invoice Amount,Igst Tax,Ship From State,Ship To State\n"
            "IN-1,2026-12-05,Shipment,403-1,1,{value},180.00,1180.00,180.00,MH,KA\n"
        )
        flipkart = (
            "Order ID,Order Item ID,Invoice ID,Buyer Invoice Date,Event Type,Item Quantity,"
            "Taxable Value,IGST Amount,Final Invoice Amount,Seller State,Buyer State\n"
            "OD1,1111111111111111,FK-1,2026-12-05,Sale,1,{value},180.00,1180.00,MH,KA\n"
        )
        for name, channel, text, column in (
            ("amazon", "amazon_in", amazon, "Tax Exclusive Gross"),
            ("flipkart", "flipkart", flipkart, "Taxable Value"),
        ):
            for value in ("9" * 30, "1000000000000", "1e400"):
                with self.subTest(name, value=value):
                    said = self.marketplace(channel, text.format(value=value))
                    self.assertIn(
                        f"'{value}' in the column '{column}' is too large. "
                        "Fix it or export the file again.",
                        said,
                    )

    def test_bank_cells(self) -> None:
        text = (
            "Date,Narration,Ref No,Debit,Credit,Balance\n"
            f"05/12/2026,UPI RECEIPT,UTR1,,{'9' * 30},1000.00\n"
        )
        response = self.post(
            "/api/v1/banking/reconcile",
            {"statement_csv": text, "brand_name": "Lemon Test Brand", "bank_name": "HDFC Bank"},
        )
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn(
            f"'{'9' * 30}' in the column 'Credit' is too large. Fix it or export the file again.",
            response.json()["result"]["plain_english_summary"],
        )


if __name__ == "__main__":
    unittest.main()
