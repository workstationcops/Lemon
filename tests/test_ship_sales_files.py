"""Sprint S1 tests: strict sales files, country reading, payment matching and fee normalisation."""

from __future__ import annotations

import json
import time
import unittest
from datetime import date
from decimal import Decimal

from fastapi.testclient import TestClient

from src.api.main import app
from src.engine.payment_match import OrderReferenceIndex
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.ingest.razorpay_csv import (
    parse_razorpay_recon_api_payload,
    parse_razorpay_settlement_csv,
    read_razorpay_settlements,
    split_fee_and_gst,
)
from src.ingest.sales_files import SalesFileError, read_csv_rows
from src.ingest.shopify_csv import (
    normalize_country,
    parse_shopify_orders,
    read_shopify_orders,
)
from src.ingest.shiprocket_csv import read_shiprocket_shipments
from src.schema import RazorpaySettlement, SafeEndState, ShopifyOrder, TriageBucket
from tests.ship_builders import (
    payment,
    razorpay_csv,
    shipment,
    shiprocket_csv,
    shopify_csv,
    shopify_order,
)

SELLER_STATE = "MH"
RECON_DATE = date(2026, 12, 31)


class TestShipSalesFiles(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)

    def _post_sales(
        self,
        shopify_text: str,
        *,
        shiprocket_text: str = "",
        razorpay_text: str = "",
    ):
        return self.client.post(
            "/api/v1/reconcile/sales",
            json={
                "seller_state": SELLER_STATE,
                "shopify_csv": shopify_text,
                "shiprocket_csv": shiprocket_text,
                "razorpay_csv": razorpay_text,
                "recon_date": RECON_DATE.isoformat(),
            },
        )

    def _balanced(self, summary) -> bool:
        total_dr = sum((p.dr for p in summary.trial_balance), Decimal("0.00"))
        total_cr = sum((p.cr for p in summary.trial_balance), Decimal("0.00"))
        return total_dr == total_cr

    # 1
    def test_case_01_payment_references_match_razorpay_payments(self) -> None:
        orders_text = shopify_csv(
            shopify_order(
                "#1001", "2026-12-05", "1050.00", "50.00",
                Payment_References="rAb12Cd34.1",
            )
            + shopify_order(
                "#1002", "2026-12-06", "2100.00", "100.00",
                Payment_References="rXy98Zt76.1",
            )
        )
        shipments_text = shiprocket_csv(
            [shipment("#1001", "1050.00"), shipment("#1002", "2100.00")]
        )
        settlements_text = razorpay_csv(
            [
                payment("rAb12Cd34.1", "1050.00"),
                payment("rXy98Zt76.1", "2100.00"),
            ]
        )
        summary = reconcile_d2c_sales(
            orders=read_shopify_orders(orders_text),
            shipments=read_shiprocket_shipments(shipments_text),
            settlements=read_razorpay_settlements(settlements_text),
            seller_state=SELLER_STATE,
            recon_date=RECON_DATE,
        )
        self.assertEqual(summary.exceptions, ())
        self.assertEqual(summary.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(summary.prepaid_settled_net_total, Decimal("3150.00"))
        self.assertTrue(self._balanced(summary))

    # 2
    def test_case_02_order_number_receipt_still_matches(self) -> None:
        orders_text = shopify_csv(
            shopify_order("#1001", "2026-12-05", "1050.00", "50.00")
            + shopify_order("#1002", "2026-12-06", "2100.00", "100.00")
        )
        shipments_text = shiprocket_csv(
            [shipment("#1001", "1050.00"), shipment("#1002", "2100.00")]
        )
        settlements_text = razorpay_csv(
            [payment("#1001", "1050.00"), payment("#1002", "2100.00")]
        )
        summary = reconcile_d2c_sales(
            orders=read_shopify_orders(orders_text),
            shipments=read_shiprocket_shipments(shipments_text),
            settlements=read_razorpay_settlements(settlements_text),
            seller_state=SELLER_STATE,
            recon_date=RECON_DATE,
        )
        self.assertEqual(summary.exceptions, ())
        self.assertEqual(summary.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(summary.prepaid_settled_net_total, Decimal("3150.00"))

    # 3
    def test_case_03_fee_including_gst_is_normalised(self) -> None:
        orders_text = shopify_csv(
            shopify_order("#5001", "2026-12-05", "1050.00", "50.00")
        )
        shipments_text = shiprocket_csv([shipment("#5001", "1050.00")])
        settlements_text = razorpay_csv(
            [
                payment(
                    "#5001", "1050.00",
                    fee="24.78", tax="3.78", credit="1025.22",
                )
            ]
        )
        summary = reconcile_d2c_sales(
            orders=read_shopify_orders(orders_text),
            shipments=read_shiprocket_shipments(shipments_text),
            settlements=read_razorpay_settlements(settlements_text),
            seller_state=SELLER_STATE,
            recon_date=RECON_DATE,
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(summary.gateway_fees_total, Decimal("21.00"))
        self.assertEqual(summary.gateway_gst_itc_total, Decimal("3.78"))
        self.assertEqual(summary.prepaid_settled_net_total, Decimal("1025.22"))

    # 4
    def test_case_04_fee_excluding_gst_stays_same(self) -> None:
        orders_text = shopify_csv(
            shopify_order("#5001", "2026-12-05", "1050.00", "50.00")
        )
        shipments_text = shiprocket_csv([shipment("#5001", "1050.00")])
        settlements_text = razorpay_csv(
            [
                payment(
                    "#5001", "1050.00",
                    fee="21.00", tax="3.78", credit="1025.22",
                )
            ]
        )
        summary = reconcile_d2c_sales(
            orders=read_shopify_orders(orders_text),
            shipments=read_shiprocket_shipments(shipments_text),
            settlements=read_razorpay_settlements(settlements_text),
            seller_state=SELLER_STATE,
            recon_date=RECON_DATE,
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(summary.gateway_fees_total, Decimal("21.00"))
        self.assertEqual(summary.gateway_gst_itc_total, Decimal("3.78"))
        self.assertEqual(summary.prepaid_settled_net_total, Decimal("1025.22"))

    # 5
    def test_case_05_refund_fee_including_gst_with_debit(self) -> None:
        text = razorpay_csv(
            [
                payment(
                    "#5002", "1000.00",
                    fee="2.96", tax="0.46", credit="0.00", debit="1002.96",
                    **{"type": "refund"},
                )
            ]
        )
        rows = parse_razorpay_settlement_csv(text)
        self.assertEqual(len(rows), 1)
        refund = rows[0]
        self.assertEqual(refund.transaction_type, "refund")
        self.assertEqual(refund.gateway_fee, Decimal("2.50"))
        self.assertEqual(refund.gateway_tax, Decimal("0.46"))
        self.assertEqual(refund.net_credit, Decimal("-1002.96"))

    # 6
    def test_case_06_missing_credit_debit_derives_net_from_normalised_fee(self) -> None:
        text = razorpay_csv(
            [
                payment(
                    "#5003", "1050.00",
                    fee="24.78", tax="3.78", credit="", debit="",
                )
            ]
        )
        rows = parse_razorpay_settlement_csv(text)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row.gateway_fee, Decimal("21.00"))
        self.assertEqual(row.gateway_tax, Decimal("3.78"))
        self.assertEqual(row.net_credit, Decimal("1025.22"))

    # 7
    def test_case_07_shared_payment_reference_is_ambiguous_not_matched(self) -> None:
        orders_text = shopify_csv(
            shopify_order(
                "#6001", "2026-12-05", "1050.00", "50.00",
                Payment_References="rSame9999.1",
            )
            + shopify_order(
                "#6002", "2026-12-06", "1050.00", "50.00",
                Payment_References="rSame9999.1",
            )
        )
        shipments_text = shiprocket_csv(
            [shipment("#6001", "1050.00"), shipment("#6002", "1050.00")]
        )
        settlements_text = razorpay_csv([payment("rSame9999.1", "1050.00")])
        orders = read_shopify_orders(orders_text)
        settlements = read_razorpay_settlements(settlements_text)
        match = OrderReferenceIndex(orders).match(settlements[0])
        self.assertEqual(match.order_key, "")
        self.assertEqual(match.matched_on, "")
        self.assertEqual(match.candidate_keys, ("6001", "6002"))

        summary = reconcile_d2c_sales(
            orders=orders,
            shipments=read_shiprocket_shipments(shipments_text),
            settlements=settlements,
            seller_state=SELLER_STATE,
            recon_date=RECON_DATE,
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        ambiguous = [
            ex for ex in summary.exceptions if ex.code == "PAYMENT_MATCHES_SEVERAL_ORDERS"
        ]
        self.assertEqual(len(ambiguous), 1)
        self.assertEqual(ambiguous[0].severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(ambiguous[0].bucket, TriageBucket.C)
        self.assertEqual(
            ambiguous[0].metadata.get("candidate_order_ids"), ["6001", "6002"]
        )
        self.assertEqual(
            [ex for ex in summary.exceptions if ex.code == "UNMATCHED_RAZORPAY_SETTLEMENT"],
            [],
        )
        self.assertEqual(summary.prepaid_settled_net_total, Decimal("0.00"))
        self.assertNotIn("Bank_Account", {p.account for p in summary.trial_balance})

    # 8
    def test_case_08_empty_shopify_file_refused(self) -> None:
        resp = self._post_sales("")
        self.assertEqual(resp.status_code, 422)
        body = resp.json()
        self.assertEqual(body["status"], "review_draft")
        self.assertEqual(body["safe_end_state"], "hard_integrity_block")
        self.assertEqual(body["error_code"], "EMPTY_FILE")
        self.assertIsNone(body["row"])
        self.assertEqual(body["column"], "")
        self.assertIn("empty", body["error"])

    # 9
    def test_case_09_binary_excel_zip_refused_as_not_csv(self) -> None:
        resp = self._post_sales("PK\x03\x04garbage")
        self.assertEqual(resp.status_code, 422)
        body = resp.json()
        self.assertEqual(body["error_code"], "NOT_A_CSV")
        self.assertEqual(body["safe_end_state"], "hard_integrity_block")
        self.assertIn("CSV", body["error"])

    # 10
    def test_case_10_shiprocket_in_shopify_slot_refused_as_wrong_file(self) -> None:
        wrong_file = shiprocket_csv([shipment("#1001", "1050.00")])
        resp = self._post_sales(wrong_file)
        self.assertEqual(resp.status_code, 422)
        body = resp.json()
        self.assertEqual(body["error_code"], "WRONG_FILE")
        self.assertIn("Shopify orders file", body["error"])

    # 11
    def test_case_11_header_only_shopify_refused_no_orders(self) -> None:
        resp = self._post_sales(shopify_csv([]))
        self.assertEqual(resp.status_code, 422)
        body = resp.json()
        self.assertEqual(body["error_code"], "NO_ORDERS")
        self.assertIn("no orders", body["error"])

    # 12
    def test_case_12_bad_numbers_report_row_and_column(self) -> None:
        bad_total_rows = shopify_order("#1001", "2026-12-05", "1050.00", "50.00")
        bad_total_rows[0]["Total"] = "abc"
        resp = self._post_sales(shopify_csv(bad_total_rows))
        self.assertEqual(resp.status_code, 422)
        body = resp.json()
        self.assertEqual(body["error_code"], "BAD_VALUE")
        self.assertEqual(body["row"], 2)
        self.assertEqual(body["column"], "Total")
        self.assertIn("'abc'", body["error"])

        bad_qty_rows = shopify_order("#1001", "2026-12-05", "1050.00", "50.00")
        bad_qty_rows[0]["Lineitem quantity"] = "one"
        resp_qty = self._post_sales(shopify_csv(bad_qty_rows))
        self.assertEqual(resp_qty.status_code, 422)
        body_qty = resp_qty.json()
        self.assertEqual(body_qty["error_code"], "BAD_VALUE")
        self.assertEqual(body_qty["row"], 2)
        self.assertEqual(body_qty["column"], "Lineitem quantity")
        self.assertIn("'one'", body_qty["error"])

    # 13
    def test_case_13_semicolon_shopify_export_accepted(self) -> None:
        rows = shopify_order(
            "#1001", "2026-12-05", "1050.00", "50.00",
            Payment_References="rAb12Cd34.1",
        )
        shopify_text = shopify_csv(rows, delimiter=";")
        resp = self._post_sales(
            shopify_text,
            shiprocket_text=shiprocket_csv([shipment("#1001", "1050.00")]),
            razorpay_text=razorpay_csv([payment("rAb12Cd34.1", "1050.00")]),
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["total_orders"], 1)
        self.assertEqual(body["safe_end_state"], "auto_verified")

    # 14
    def test_case_14_foreign_shipping_country_never_maps_indian_state(self) -> None:
        rows: list[dict[str, str]] = []
        for name, province in (
            ("#US1", "GA"),
            ("#US2", "TN"),
            ("#US3", "OR"),
            ("#US4", "CA"),
        ):
            rows.extend(
                shopify_order(
                    name, "2026-12-05", "1050.00", "50.00",
                    state=province, country="US",
                )
            )
        orders = read_shopify_orders(shopify_csv(rows))
        self.assertEqual(len(orders), 4)
        for order in orders:
            self.assertEqual(order.shipping_country, "US")
            self.assertEqual(order.buyer_state, "")
        summary = reconcile_d2c_sales(
            orders=orders,
            shipments=[],
            settlements=[],
            seller_state=SELLER_STATE,
            recon_date=RECON_DATE,
        )
        for line in summary.outward_lines:
            self.assertNotIn(line.place_of_supply, {"30", "33", "21"})

    # 15
    def test_case_15_india_country_alias_and_state_kept(self) -> None:
        rows = shopify_order(
            "#IN1", "2026-12-05", "1050.00", "50.00",
            state="GA", country="India",
        )
        orders = read_shopify_orders(shopify_csv(rows))
        self.assertEqual(orders[0].shipping_country, "IN")
        self.assertEqual(orders[0].buyer_state, "GA")
        self.assertEqual(normalize_country(""), "")
        self.assertEqual(normalize_country(" bharat "), "IN")
        self.assertEqual(normalize_country(" ind "), "IN")
        self.assertEqual(normalize_country(" us "), "US")

    # 16
    def test_case_16_tax_lines_rates_and_amounts(self) -> None:
        rows = shopify_order(
            "#TAX1", "2026-12-05", "1050.00", "50.00",
            Tax_1_Name="CGST 9%", Tax_1_Value="90.00",
            Tax_2_Name="SGST 9%", Tax_2_Value="90.00",
            Tax_3_Name="IGST 5%", Tax_3_Value="50.00",
            Tax_4_Name="Shipping tax", Tax_4_Value="1.00",
        )
        orders = read_shopify_orders(shopify_csv(rows))
        tax_lines = orders[0].tax_lines
        self.assertEqual(len(tax_lines), 4)
        self.assertEqual(
            [line.rate_pct for line in tax_lines],
            [Decimal("18"), Decimal("18"), Decimal("5"), None],
        )
        self.assertEqual(
            [line.amount for line in tax_lines],
            [
                Decimal("90.00"),
                Decimal("90.00"),
                Decimal("50.00"),
                Decimal("1.00"),
            ],
        )

    # 17
    def test_case_17_lowercase_spaced_headers_parse_same(self) -> None:
        csv_text = (
            " name , created at , financial status , fulfillment status ,"
            " shipping province , subtotal , shipping , discount amount , taxes , total ,"
            " lineitem quantity , lineitem name , lineitem price , lineitem sku \n"
            "#1001,2026-12-05 11:00:00 +0530,paid,fulfilled,MH,"
            "1050.00,0.00,0.00,50.00,1050.00,1,Cotton Tee,1050.00,TEE-1\n"
        )
        orders = read_shopify_orders(csv_text)
        self.assertEqual(len(orders), 1)
        order = orders[0]
        self.assertEqual(order.order_id, "#1001")
        self.assertEqual(order.order_date, date(2026, 12, 5))
        self.assertEqual(order.buyer_state, "MH")
        self.assertEqual(order.taxes, Decimal("50.00"))
        self.assertEqual(order.total, Decimal("1050.00"))
        self.assertEqual(len(order.lines), 1)
        self.assertEqual(order.lines[0].sku, "TEE-1")
        self.assertEqual(order.lines[0].unit_price, Decimal("1050.00"))
        lenient_orders = parse_shopify_orders(csv_text)
        self.assertEqual(len(lenient_orders), 1)
        self.assertEqual(lenient_orders[0].order_id, "#1001")
        self.assertEqual(lenient_orders[0].total, Decimal("1050.00"))

    # 18
    def test_case_18_missing_taxes_column_refused_with_message(self) -> None:
        csv_text = (
            "Name,Created at,Financial Status,Total,Shipping Province\n"
            "#1001,2026-12-05,paid,1050.00,MH\n"
        )
        resp = self._post_sales(csv_text)
        self.assertEqual(resp.status_code, 422)
        body = resp.json()
        self.assertEqual(body["error_code"], "MISSING_COLUMNS")
        self.assertIn("Taxes", body["error"])
        self.assertIsNone(body["row"])
        self.assertEqual(body["column"], "")

    # 19
    def test_case_19_bad_payment_math_is_needs_review_not_hard_block(self) -> None:
        orders_text = shopify_csv(
            shopify_order("#3001", "2026-12-05", "1050.00", "50.00")
        )
        shipments_text = shiprocket_csv([shipment("#3001", "1050.00")])
        settlements_text = razorpay_csv(
            [
                payment(
                    "#3001", "1050.00",
                    fee="21.00", tax="3.78", credit="900.00",
                )
            ]
        )
        summary = reconcile_d2c_sales(
            orders=read_shopify_orders(orders_text),
            shipments=read_shiprocket_shipments(shipments_text),
            settlements=read_razorpay_settlements(settlements_text),
            seller_state=SELLER_STATE,
            recon_date=RECON_DATE,
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertNotEqual(summary.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        math_errors = [
            ex for ex in summary.exceptions if ex.code == "RAZORPAY_SETTLEMENT_MATH_ERROR"
        ]
        self.assertEqual(len(math_errors), 1)
        self.assertEqual(math_errors[0].severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(math_errors[0].bucket, TriageBucket.C)
        self.assertEqual(summary.gateway_fees_total, Decimal("0.00"))
        self.assertEqual(summary.gateway_gst_itc_total, Decimal("0.00"))
        self.assertEqual(summary.prepaid_settled_net_total, Decimal("0.00"))
        accounts = {p.account for p in summary.trial_balance}
        self.assertNotIn("Bank_Account", accounts)
        self.assertNotIn("Payment_Gateway_Fee_Expense", accounts)
        self.assertNotIn("Input_GST_ITC_Services", accounts)
        self.assertTrue(self._balanced(summary))

    # 20
    def test_case_20_order_reference_index_scales_to_5000(self) -> None:
        orders = [
            ShopifyOrder(
                order_id=f"#{i}",
                order_date=date(2026, 12, 1),
                payment_references=(f"ref{i:06d}.1",),
            )
            for i in range(1, 5001)
        ]
        settlements = [
            RazorpaySettlement(
                entity_id=f"pay_{i}",
                order_id="",
                match_references=(f"ref{i:06d}",),
            )
            for i in range(1, 5001)
        ]
        t0 = time.perf_counter()
        index = OrderReferenceIndex(orders)
        matches = [index.match(settlement) for settlement in settlements]
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 2.0)
        for i, match in enumerate(matches, start=1):
            self.assertEqual(match.order_key, str(i))
            self.assertEqual(match.matched_on, "payment_reference")

    # --- Additional adversarial/edge coverage from the sprint contract ---

    def test_read_csv_rows_quoted_newline_line_number_and_duplicate_column(self) -> None:
        text = (
            "Name,Name,Taxes,Total,Notes\n"
            'first,second,50.00,1050.00,"line one\nline two"\n'
            "   , , , ,\n"
        )
        rows = read_csv_rows(
            text,
            file_label="Test file",
            known_columns=frozenset({"Name", "Taxes", "Total", "Notes"}),
            required=(("Name",),),
        )
        self.assertEqual(len(rows), 1)
        line_num, row = rows[0]
        self.assertEqual(line_num, 3)
        self.assertEqual(row["Name"], "first")
        self.assertEqual(row["Taxes"], "50.00")
        self.assertEqual(row["Notes"], "line one\nline two")

    def test_read_csv_rows_wrong_file_checked_before_missing_columns(self) -> None:
        with self.assertRaises(SalesFileError) as ctx:
            read_csv_rows(
                "Name,Notes\n#1,hello\n",
                file_label="Shopify orders file",
                known_columns=frozenset({"Name", "Taxes", "Total", "Notes"}),
                required=(("Taxes",), ("Total",)),
                min_known=3,
            )
        self.assertEqual(ctx.exception.code, "WRONG_FILE")
        self.assertIn("does not look like a Shopify orders file", str(ctx.exception))

        with self.assertRaises(SalesFileError) as ctx2:
            read_csv_rows(
                "Name,Taxes,Notes\n#1,50.00,hello\n",
                file_label="Shopify orders file",
                known_columns=frozenset({"Name", "Taxes", "Total", "Notes"}),
                required=(("Taxes",), ("Total",), ("Shipping",)),
                min_known=3,
            )
        self.assertEqual(ctx2.exception.code, "MISSING_COLUMNS")
        self.assertIn("'Total'", str(ctx2.exception))
        self.assertIn("'Shipping'", str(ctx2.exception))

    def test_read_csv_rows_not_a_csv_and_whitespace_only(self) -> None:
        with self.assertRaises(SalesFileError) as ctx:
            read_csv_rows(
                "\ufeff   \n",
                file_label="Shopify orders file",
                known_columns=frozenset({"Name", "Taxes", "Total"}),
                required=(),
            )
        self.assertEqual(ctx.exception.code, "EMPTY_FILE")

        with self.assertRaises(SalesFileError) as ctx2:
            read_csv_rows(
                "Name,Taxes,Total\n#1,50\x00,1050\n",
                file_label="Shopify orders file",
                known_columns=frozenset({"Name", "Taxes", "Total"}),
                required=(),
            )
        self.assertEqual(ctx2.exception.code, "NOT_A_CSV")

    def test_read_csv_rows_bom_and_unknown_header_preserved(self) -> None:
        text = "\ufeff name ,taxes,total, extra header \n#1,50.00,1050.00,keep me\n"
        rows = read_csv_rows(
            text,
            file_label="Test file",
            known_columns=frozenset({"Name", "Taxes", "Total"}),
            required=(("Name",), ("Taxes",), ("Total",)),
        )
        self.assertEqual(len(rows), 1)
        _, row = rows[0]
        self.assertEqual(row["Name"], "#1")
        self.assertEqual(row["extra header"], "keep me")

    def test_payment_match_levels_normalisation_and_ambiguity(self) -> None:
        orders = [
            ShopifyOrder(
                order_id="#1",
                order_date=date(2026, 12, 1),
                payment_references=("Ref.ABC.1",),
                shopify_id="gid://shopify/Order/111",
            ),
            ShopifyOrder(
                order_id="#2",
                order_date=date(2026, 12, 1),
                shopify_id="gid://shopify/Order/222",
            ),
            ShopifyOrder(
                order_id="#3",
                order_date=date(2026, 12, 1),
                shopify_id="gid://shopify/Order/222",
            ),
            ShopifyOrder(order_id="#", order_date=date(2026, 12, 1), payment_references=("",)),
        ]
        index = OrderReferenceIndex(orders)
        by_ref = index.match(
            RazorpaySettlement(
                entity_id="p1", order_id="", match_references=("ref.abc",)
            )
        )
        self.assertEqual(by_ref.order_key, "1")
        self.assertEqual(by_ref.matched_on, "payment_reference")
        self.assertEqual(by_ref.candidate_keys, ())

        by_order_no = index.match(
            RazorpaySettlement(entity_id="p2", order_id="#2", match_references=())
        )
        self.assertEqual(by_order_no.order_key, "2")
        self.assertEqual(by_order_no.matched_on, "order_number")

        ambiguous_id = index.match(
            RazorpaySettlement(
                entity_id="p3",
                order_id="",
                match_references=("gid://shopify/Order/222",),
            )
        )
        self.assertEqual(ambiguous_id.order_key, "")
        self.assertEqual(ambiguous_id.candidate_keys, ("2", "3"))

        by_id = OrderReferenceIndex(
            [
                ShopifyOrder(
                    order_id="#9",
                    order_date=date(2026, 12, 1),
                    shopify_id="gid://shopify/Order/999",
                )
            ]
        ).match(
            RazorpaySettlement(
                entity_id="p4",
                order_id="",
                match_references=("gid://shopify/Order/999",),
            )
        )
        self.assertEqual(by_id.order_key, "9")
        self.assertEqual(by_id.matched_on, "shopify_id")

        no_match = index.match(
            RazorpaySettlement(entity_id="p5", order_id="#404", match_references=())
        )
        self.assertEqual(no_match.order_key, "")
        self.assertEqual(no_match.matched_on, "")
        self.assertEqual(no_match.candidate_keys, ())

    def test_fee_split_rules_and_exclusive_header(self) -> None:
        self.assertEqual(
            split_fee_and_gst(
                gross=Decimal("1050.00"),
                fee=Decimal("30.00"),
                tax=Decimal("0.00"),
                net_credit=Decimal("1020.00"),
                is_refund=False,
            ),
            Decimal("30.00"),
        )
        self.assertEqual(
            split_fee_and_gst(
                gross=Decimal("1050.00"),
                fee=Decimal("2.00"),
                tax=Decimal("3.00"),
                net_credit=None,
                is_refund=False,
            ),
            Decimal("2.00"),
        )
        self.assertEqual(
            split_fee_and_gst(
                gross=Decimal("1000.00"),
                fee=Decimal("2.96"),
                tax=Decimal("0.46"),
                net_credit=Decimal("-1003.42"),
                is_refund=True,
            ),
            Decimal("2.96"),
        )
        self.assertEqual(
            split_fee_and_gst(
                gross=Decimal("1000.00"),
                fee=Decimal("2.96"),
                tax=Decimal("0.46"),
                net_credit=Decimal("-1002.96"),
                is_refund=True,
            ),
            Decimal("2.50"),
        )
        self.assertEqual(
            split_fee_and_gst(
                gross=Decimal("1050.00"),
                fee=Decimal("24.78"),
                tax=Decimal("3.78"),
                net_credit=Decimal("999.00"),
                is_refund=False,
            ),
            Decimal("24.78"),
        )
        self.assertEqual(
            split_fee_and_gst(
                gross=Decimal("1050.00"),
                fee=Decimal("21.00"),
                tax=Decimal("3.78"),
                net_credit=None,
                is_refund=False,
            ),
            Decimal("21.00"),
        )
        self.assertEqual(
            split_fee_and_gst(
                gross=Decimal("1050.00"),
                fee=Decimal("24.78"),
                tax=Decimal("3.78"),
                net_credit=None,
                is_refund=False,
            ),
            Decimal("21.00"),
        )
        # One-paisa tolerance still recognises the net_credit match.
        self.assertEqual(
            split_fee_and_gst(
                gross=Decimal("1050.00"),
                fee=Decimal("24.78"),
                tax=Decimal("3.78"),
                net_credit=Decimal("1025.23"),
                is_refund=False,
            ),
            Decimal("21.00"),
        )
        exclusive_csv = (
            "entity_id,amount,fee (exclusive tax),tax,credit,settlement_utr\n"
            "pay_ex,1050.00,24.78,3.78,1025.22,UTR_EX\n"
        )
        rows = read_razorpay_settlements(exclusive_csv)
        self.assertEqual(rows[0].gateway_fee, Decimal("24.78"))

    def test_razorpay_match_references_notes_payment_id_and_api_payload(self) -> None:
        notes_json = json.dumps(
            {
                "shopify_order_id": "#1001",
                "customer": "Aarav",
                "reference_no": "REF-9",
                "order_id": "ORD-2",
            }
        )
        text = razorpay_csv(
            [
                payment(
                    "rcpt_1", "1050.00",
                    credit="1025.22", fee="21.00", tax="3.78",
                    entity_id="ent_1", payment_id="pay_col_1",
                    notes=notes_json, settlement_utr="UTR_1",
                )
            ]
        )
        rows = read_razorpay_settlements(text)
        self.assertEqual(len(rows), 1)
        settlement = rows[0]
        self.assertEqual(settlement.payment_id, "pay_col_1")
        self.assertEqual(
            settlement.match_references,
            ("rcpt_1", "#1001", "REF-9", "ORD-2", "pay_col_1", "ent_1"),
        )

        distinct_order_id_csv = (
            "entity_id,order_receipt,order_id,payment_id,amount,fee,tax,credit\n"
            "ent_2,rcpt_2,ORD-COL,pay_col_2,1050.00,21.00,3.78,1025.22\n"
        )
        distinct_row = read_razorpay_settlements(distinct_order_id_csv)[0]
        self.assertEqual(distinct_row.order_id, "rcpt_2")
        self.assertEqual(
            distinct_row.match_references,
            ("rcpt_2", "ORD-COL", "pay_col_2", "ent_2"),
        )

        api_rows = parse_razorpay_recon_api_payload(
            {
                "items": [
                    {
                        "entity_id": "pay_api_fee",
                        "type": "payment",
                        "amount": 105000,
                        "fee": 2478,
                        "tax": 378,
                        "order_receipt": "#1001",
                        "payment_id": "pay_api_col",
                        "notes": {"shopify_order_reference": "REFAPI"},
                    },
                    {
                        "entity_id": "pay_api_ref",
                        "type": "refund",
                        "amount": 100000,
                        "fee": 296,
                        "tax": 46,
                        "debit": 100296,
                        "settlement_utr": "UTR_API",
                    },
                ]
            }
        )
        self.assertEqual(api_rows[0].gateway_fee, Decimal("21.00"))
        self.assertEqual(api_rows[0].gateway_tax, Decimal("3.78"))
        self.assertEqual(api_rows[0].net_credit, Decimal("1025.22"))
        self.assertEqual(api_rows[0].payment_id, "pay_api_col")
        self.assertEqual(
            api_rows[0].match_references,
            ("#1001", "REFAPI", "pay_api_col", "pay_api_fee"),
        )
        self.assertEqual(api_rows[1].gateway_fee, Decimal("2.50"))
        self.assertEqual(api_rows[1].net_credit, Decimal("-1002.96"))

    def test_shopify_references_shopify_id_and_billing_country_fallback(self) -> None:
        rows = shopify_order(
            "#REF1", "2026-12-05", "1050.00", "50.00",
            Id="gid://shopify/Order/12345",
            Payment_References="aaa111,bbb222;ccc333+ddd444|eee555,aaa111,short",
        )
        order = parse_shopify_orders(shopify_csv(rows))[0]
        self.assertEqual(order.shopify_id, "gid://shopify/Order/12345")
        self.assertEqual(
            order.payment_references,
            ("aaa111", "bbb222", "ccc333", "ddd444", "eee555"),
        )

        id_only_csv = (
            "Id,Created at,Taxes,Total,Financial Status,Fulfillment Status,Payment Method\n"
            "777,2026-12-05,50.00,1050.00,paid,fulfilled,Razorpay\n"
        )
        id_only_order = read_shopify_orders(id_only_csv)[0]
        self.assertEqual(id_only_order.order_id, "777")
        self.assertEqual(id_only_order.shopify_id, "")

        fallback_csv = (
            "Name,Created at,Taxes,Total,Billing Country,Billing Province,"
            "Shipping Country,Shipping Province,Shipping Province Name\n"
            "#CF1,2026-12-05,50.00,1050.00,US,GA,,,\n"
        )
        fallback_order = read_shopify_orders(fallback_csv)[0]
        self.assertEqual(fallback_order.shipping_country, "US")
        self.assertEqual(fallback_order.buyer_state, "")

    def test_strict_readers_optional_blank_and_header_only_errors(self) -> None:
        self.assertEqual(read_razorpay_settlements(""), [])
        self.assertEqual(read_razorpay_settlements("   "), [])
        self.assertEqual(read_shiprocket_shipments(""), [])
        self.assertEqual(read_shiprocket_shipments("\ufeff"), [])
        with self.assertRaises(SalesFileError) as ctx:
            read_razorpay_settlements(
                "entity_id,amount,fee,tax,credit,debit\n"
            )
        self.assertEqual(ctx.exception.code, "NO_ORDERS")
        self.assertIn("Razorpay settlement file has no rows", str(ctx.exception))
        with self.assertRaises(SalesFileError) as ctx2:
            read_shiprocket_shipments("Channel Order ID,Status,Order Total\n")
        self.assertEqual(ctx2.exception.code, "NO_ORDERS")
        self.assertIn("Shiprocket orders file has no rows", str(ctx2.exception))


if __name__ == "__main__":
    unittest.main()
