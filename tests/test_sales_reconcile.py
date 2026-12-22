"""Unit tests for F02: Shopify + Shiprocket COD/RTO + Razorpay Clearing reconciler."""

from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from src.engine.reconcile_sales import reconcile_d2c_sales
from src.ingest.razorpay_csv import (
    parse_razorpay_recon_api_payload,
    parse_razorpay_settlement_csv,
)
from src.ingest.shiprocket_csv import parse_shiprocket_csv
from src.ingest.shopify_csv import normalize_state_code, parse_decimal, parse_shopify_orders
from src.schema import PaymentMode, SafeEndState, ShipmentStatus, TaxSupplyType, TriageBucket

ROOT = Path(__file__).resolve().parents[1]
SAMPLE_DIR = ROOT / "datasets" / "sample_d2c_month"


class TestD2CSalesReconciliation(unittest.TestCase):
    def _assert_trial_balance_zero(self, summary) -> None:
        total_dr = sum((p.dr for p in summary.trial_balance), Decimal("0.00"))
        total_cr = sum((p.cr for p in summary.trial_balance), Decimal("0.00"))
        self.assertEqual(total_dr, total_cr)

    def test_multiline_shopify_csv_and_b2b_gstin_extraction(self) -> None:
        csv_text = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,"
            "Lineitem quantity,Lineitem name,Lineitem price,Lineitem sku,Notes\n"
            "#1004,2026-12-05 11:05:00 +0530,paid,fulfilled,Razorpay,"
            "Gujarat,2998.00,0.00,0.00,149.90,3147.90,1,Hoodie,1999.00,HOD-1,"
            "GoKwik B2B GSTIN: 24ABCDE1234F1Z5\n"
            "#1004,2026-12-05 11:05:00 +0530,,,,,,,,,,"
            "1,Cap,999.00,CAP-1,\n"
        )
        orders = parse_shopify_orders(csv_text)
        self.assertEqual(len(orders), 1)
        order = orders[0]
        self.assertEqual(order.order_id, "#1004")
        self.assertEqual(order.buyer_state, "GJ")
        self.assertEqual(order.buyer_gstin, "24ABCDE1234F1Z5")
        self.assertEqual(order.payment_mode, PaymentMode.PREPAID)
        self.assertEqual(len(order.lines), 2)
        self.assertEqual(order.total, Decimal("3147.90"))

    def test_clean_prepaid_cod_and_rto_credit_note_auto_verified(self) -> None:
        shopify_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total\n"
            "#1001,2026-12-02,paid,fulfilled,Razorpay,Maharashtra,1903.81,0.00,0.00,95.19,1999.00\n"
            "#1002,2026-12-03,pending,fulfilled,Cash on Delivery (COD),Karnataka,2380.00,0.00,0.00,119.00,2499.00\n"
            "#1003,2026-12-04,pending,fulfilled,Cash on Delivery (COD),Delhi,1713.33,0.00,0.00,85.67,1799.00\n"
        )
        shiprocket_csv = (
            "Channel Order ID,AWB Code,Courier Company,Status,Payment Mode,"
            "Order Total,COD Amount,Remitted Amount,Remittance UTR,Remittance Date,"
            "Forward Freight,RTO Freight,Weight Discrepancy,Shipped Date,RTO Delivered Date\n"
            "#1001,AWB1,Delhivery,Delivered,Prepaid,1999.00,0.00,0.00,,,60.00,0.00,0.00,2026-12-02,\n"
            "#1002,AWB2,Bluedart,Delivered,COD,2499.00,2499.00,2499.00,UTR1002,2026-12-10,80.00,0.00,0.00,2026-12-03,\n"
            "#1003,AWB3,Xpressbees,RTO Delivered,COD,1799.00,1799.00,0.00,,,70.00,65.00,0.00,2026-12-04,2026-12-11\n"
        )
        razorpay_csv = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,settlement_utr,settled_at\n"
            "pay_1,#1001,payment,1999.00,39.98,7.20,1951.82,RZP1001,2026-12-05\n"
        )

        summary = reconcile_d2c_sales(
            orders=parse_shopify_orders(shopify_csv),
            shipments=parse_shiprocket_csv(shiprocket_csv),
            settlements=parse_razorpay_settlement_csv(razorpay_csv),
            seller_state="Maharashtra",
            recon_date=date(2026, 12, 14),
        )

        self.assertEqual(summary.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(summary.gross_sales_total, Decimal("6297.00"))
        self.assertEqual(summary.rto_credit_notes_total, Decimal("1799.00"))
        self.assertEqual(summary.net_gst_sales_total, Decimal("4498.00"))
        self.assertEqual(summary.prepaid_settled_net_total, Decimal("1951.82"))
        self.assertEqual(summary.gateway_gst_itc_total, Decimal("7.20"))
        self.assertEqual(summary.cod_remitted_total, Decimal("2499.00"))
        self.assertEqual(summary.cod_pending_total, Decimal("0.00"))
        self.assertEqual(summary.freight_and_rto_charges_total, Decimal("275.00"))
        self.assertEqual(len(summary.credit_notes), 1)
        cn = summary.credit_notes[0]
        self.assertEqual(cn.credit_note_no, "CN-2627-12-0001")
        self.assertLessEqual(len(cn.credit_note_no), 16)
        self.assertEqual(cn.supply_type, TaxSupplyType.INTER_STATE)
        self.assertEqual(cn.igst, Decimal("85.67"))
        self.assertEqual(cn.taxable_value, Decimal("1713.33"))
        self._assert_trial_balance_zero(summary)

        tb = {p.account: (p.dr, p.cr) for p in summary.trial_balance}
        self.assertEqual(tb["Output_CGST"], tb["Output_SGST"])
        self.assertNotIn("Razorpay_Clearing_Asset", tb)
        self.assertNotIn("Shiprocket_COD_Clearing_Asset", tb)

    def test_rto_undelivered_and_rto_in_transit_never_issue_credit_note(self) -> None:
        shopify_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total\n"
            "#2001,2026-12-05,pending,fulfilled,COD,KA,1000.00,0.00,0.00,50.00,1050.00\n"
            "#2002,2026-12-05,pending,fulfilled,COD,KA,1000.00,0.00,0.00,50.00,1050.00\n"
        )
        shiprocket_csv = (
            "Order ID,AWB,Status,Payment Mode,Order Total,COD Amount\n"
            "#2001,AWB2001,RTO In Transit,COD,1050.00,1050.00\n"
            "#2002,AWB2002,RTO Undelivered,COD,1050.00,1050.00\n"
        )
        summary = reconcile_d2c_sales(
            orders=parse_shopify_orders(shopify_csv),
            shipments=parse_shiprocket_csv(shiprocket_csv),
            settlements=[],
            seller_state="MH",
            recon_date=date(2026, 12, 14),
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(len(summary.credit_notes), 0)
        self.assertEqual(len(summary.exceptions), 2)
        self.assertTrue(
            all(ex.code == "RTO_IN_TRANSIT_PENDING_RECEIPT" for ex in summary.exceptions)
        )
        self._assert_trial_balance_zero(summary)

    def test_prepaid_rto_delivered_refund_with_credit_zero_and_fee_itc(self) -> None:
        shopify_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Tags\n"
            "#2002,2026-12-02,refunded,fulfilled,Razorpay,MH,1000.00,0.00,0.00,50.00,1050.00,coupon_code_sale\n"
        )
        shiprocket_csv = (
            "Order ID,AWB,Status,Payment Mode,Order Total,COD Amount,RTO Delivered Date\n"
            "#2002,AWB2002,RTO Delivered,Prepaid,1050.00,0.00,2026-12-09\n"
        )
        # Real Razorpay export populates credit=0.00 alongside debit on refund rows (plus refund fee + GST).
        razorpay_csv = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at\n"
            "pay_2002,#2002,payment,1050.00,21.00,3.78,1025.22,0.00,UTR2002,2026-12-04\n"
            "rfnd_2002,#2002,refund,1050.00,5.00,0.90,0.00,1055.90,UTR2002R,2026-12-10\n"
        )
        orders = parse_shopify_orders(shopify_csv)
        self.assertEqual(orders[0].payment_mode, PaymentMode.PREPAID)
        summary = reconcile_d2c_sales(
            orders=orders,
            shipments=parse_shiprocket_csv(shiprocket_csv),
            settlements=parse_razorpay_settlement_csv(razorpay_csv),
            seller_state="MH",
            recon_date=date(2026, 12, 14),
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(len(summary.credit_notes), 1)
        self.assertEqual(summary.gateway_fees_total, Decimal("26.00"))
        self.assertEqual(summary.gateway_gst_itc_total, Decimal("4.68"))
        tb_accounts = {p.account for p in summary.trial_balance}
        self.assertNotIn("Customer_Refund_Payable", tb_accounts)
        self.assertNotIn("Razorpay_Clearing_Asset", tb_accounts)
        self._assert_trial_balance_zero(summary)

    def test_unrefunded_prepaid_rto_and_refund_without_credit_note_flagged(self) -> None:
        shopify_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total\n"
            "#2101,2026-12-02,paid,fulfilled,Razorpay,MH,1000.00,0.00,0.00,50.00,1050.00\n"
            "#2102,2026-12-02,paid,fulfilled,Razorpay,MH,1000.00,0.00,0.00,50.00,1050.00\n"
        )
        shiprocket_csv = (
            "Order ID,AWB,Status,Payment Mode,Order Total,COD Amount,RTO Delivered Date\n"
            "#2101,AWB2101,RTO Delivered,Prepaid,1050.00,0.00,2026-12-09\n"
            "#2102,AWB2102,Delivered,Prepaid,1050.00,0.00,\n"
        )
        razorpay_csv = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at\n"
            "pay_2101,#2101,payment,1050.00,21.00,3.78,1025.22,0.00,UTR2101,2026-12-04\n"
            "pay_2102,#2102,payment,1050.00,21.00,3.78,1025.22,0.00,UTR2102,2026-12-04\n"
            "rfnd_2102,#2102,refund,1050.00,0.00,0.00,0.00,1050.00,UTR2102R,2026-12-10\n"
        )
        summary = reconcile_d2c_sales(
            orders=parse_shopify_orders(shopify_csv),
            shipments=parse_shiprocket_csv(shiprocket_csv),
            settlements=parse_razorpay_settlement_csv(razorpay_csv),
            seller_state="MH",
            recon_date=date(2026, 12, 14),
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        codes = {ex.code for ex in summary.exceptions}
        self.assertIn("PREPAID_RTO_REFUND_PENDING", codes)
        self.assertIn("REFUND_WITHOUT_CREDIT_NOTE", codes)
        self._assert_trial_balance_zero(summary)

    def test_partial_cod_clean_and_invalid_split_never_crashes(self) -> None:
        shopify_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Tags\n"
            "#2003,2026-12-03,partially_paid,fulfilled,GoKwik,MH,1903.81,0.00,0.00,95.19,1999.00,\n"
        )
        shiprocket_csv = (
            "Order ID,AWB,Status,Payment Mode,Order Total,COD Amount,Remitted Amount,Remittance UTR\n"
            "#2003,AWB2003,Delivered,Partial COD,1999.00,1799.00,1798.98,UTR2003\n"
        )
        razorpay_csv = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,settlement_utr,settled_at\n"
            "pay_2003,#2003,payment,199.98,4.00,0.72,195.26,RZP2003,2026-12-05\n"
        )
        summary = reconcile_d2c_sales(
            orders=parse_shopify_orders(shopify_csv),
            shipments=parse_shiprocket_csv(shiprocket_csv),
            settlements=parse_razorpay_settlement_csv(razorpay_csv),
            seller_state="MH",
            recon_date=date(2026, 12, 14),
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(summary.rounding_drift_total, Decimal("0.04"))
        self._assert_trial_balance_zero(summary)

        # Corrupted COD > Order Total must HARD_INTEGRITY_BLOCK, never raise UnbalancedVoucherError!
        bad_sr = (
            "Order ID,AWB,Status,Payment Mode,Order Total,COD Amount\n"
            "#2003,AWB2003,Delivered,Partial COD,1999.00,2500.00\n"
        )
        blocked = reconcile_d2c_sales(
            orders=parse_shopify_orders(shopify_csv),
            shipments=parse_shiprocket_csv(bad_sr),
            settlements=[],
            seller_state="MH",
            recon_date=date(2026, 12, 14),
        )
        self.assertEqual(blocked.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("INVALID_PARTIAL_COD_SPLIT", {e.code for e in blocked.exceptions})

        # Missing Shiprocket row for Partial COD must emit PARTIAL_COD_SPLIT_UNKNOWN
        missing_sr = reconcile_d2c_sales(
            orders=parse_shopify_orders(shopify_csv),
            shipments=[],
            settlements=[],
            seller_state="MH",
            recon_date=date(2026, 12, 14),
        )
        self.assertEqual(missing_sr.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("PARTIAL_COD_SPLIT_UNKNOWN", {e.code for e in missing_sr.exceptions})

    def test_cancelled_order_never_swallows_razorpay_cash_or_shiprocket_charges(self) -> None:
        shopify_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Cancelled at,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total\n"
            "#4001,2026-12-01,paid,,2026-12-02,Razorpay,MH,1000.00,0.00,0.00,50.00,1050.00\n"
        )
        shiprocket_csv = (
            "Order ID,AWB,Status,Payment Mode,Order Total,Forward Freight\n"
            "#4001,AWB4001,Cancelled,Prepaid,1050.00,55.00\n"
        )
        razorpay_csv = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,settlement_utr,settled_at\n"
            "pay_4001,#4001,payment,1050.00,21.00,3.78,1025.22,UTR4001,2026-12-03\n"
        )
        summary = reconcile_d2c_sales(
            orders=parse_shopify_orders(shopify_csv),
            shipments=parse_shiprocket_csv(shiprocket_csv),
            settlements=parse_razorpay_settlement_csv(razorpay_csv),
            seller_state="MH",
            recon_date=date(2026, 12, 14),
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        codes = {ex.code for ex in summary.exceptions}
        self.assertIn("CANCELLED_ORDER_HAS_SETTLEMENT", codes)
        self.assertIn("CANCELLED_ORDER_HAS_COURIER_CHARGES", codes)
        self.assertEqual(summary.prepaid_settled_net_total, Decimal("1025.22"))
        self.assertEqual(summary.freight_and_rto_charges_total, Decimal("55.00"))
        self._assert_trial_balance_zero(summary)

    def test_duplicate_orders_entities_awbs_and_cross_mode_collisions(self) -> None:
        shopify_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total\n"
            "#5001,2026-12-01,paid,fulfilled,Razorpay,,1000.00,0.00,0.00,50.00,1050.00\n"
            "#5001,2026-12-01,paid,fulfilled,Razorpay,MH,1000.00,0.00,0.00,50.00,1050.00\n"
            "#5002,2026-12-01,pending,fulfilled,COD,MH,1000.00,0.00,0.00,50.00,1050.00\n"
        )
        shiprocket_csv = (
            "Order ID,AWB,Status,Payment Mode,Order Total,COD Amount,Remitted Amount,Remittance UTR,Remittance Date\n"
            "#5001,AWB_DUP,Delivered,Prepaid,1050.00,0.00,1050.00,UTR_COLLIDE,2026-12-05\n"
            "#5002,AWB_DUP,Delivered,COD,1050.00,1050.00,1050.00,UTR_COLLIDE,2026-12-06\n"
        )
        razorpay_csv = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,settlement_utr,settled_at\n"
            "pay_5001,#5001,payment,1050.00,21.00,3.78,1025.22,UTR_COLLIDE,2026-12-05\n"
            "pay_5001,#5001,payment,1050.00,21.00,3.78,1025.22,UTR_COLLIDE,2026-12-05\n"
            "pay_5002,#5002,payment,1050.00,21.00,3.78,1025.22,UTR_5002,2026-12-05\n"
            "adj_5001,#5001,chargeback,1050.00,0.00,0.00,0.00,UTR_CB,2026-12-06\n"
        )
        summary = reconcile_d2c_sales(
            orders=parse_shopify_orders(shopify_csv),
            shipments=parse_shiprocket_csv(shiprocket_csv),
            settlements=parse_razorpay_settlement_csv(razorpay_csv),
            seller_state="MH",
            recon_date=date(2026, 12, 14),
        )
        codes = {ex.code for ex in summary.exceptions}
        self.assertIn("DUPLICATE_SHOPIFY_ORDER", codes)
        self.assertIn("DUPLICATE_SHIPROCKET_AWB", codes)
        self.assertIn("DUPLICATE_RAZORPAY_ENTITY", codes)
        self.assertIn("UTR_DATE_MISMATCH", codes)
        self.assertIn("CROSS_SOURCE_UTR_COLLISION", codes)
        self.assertIn("MISSING_BUYER_STATE", codes)
        self.assertIn("UNEXPECTED_COD_REMITTANCE", codes)
        self.assertIn("COD_ORDER_HAS_RAZORPAY_PAYMENT", codes)
        self.assertIn("RAZORPAY_UNHANDLED_TX_TYPE", codes)
        # Duplicate entity_id must NOT double-post Razorpay net settlement!
        self.assertEqual(summary.prepaid_settled_net_total, Decimal("1025.22"))
        self._assert_trial_balance_zero(summary)

    def test_broken_razorpay_math_triggers_hard_integrity_block(self) -> None:
        shopify_csv = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total\n"
            "#3001,2026-12-05,paid,fulfilled,Razorpay,MH,1000.00,0.00,0.00,50.00,1050.00\n"
        )
        shiprocket_csv = (
            "Order ID,AWB,Status,Payment Mode,Order Total,COD Amount\n"
            "#3001,AWB3001,Delivered,Prepaid,1050.00,0.00\n"
        )
        razorpay_csv = (
            "entity_id,order_receipt,type,amount,fee,tax,credit,settlement_utr\n"
            "pay_bad,#3001,payment,1050.00,21.00,3.78,900.00,UTR_BAD\n"
        )
        summary = reconcile_d2c_sales(
            orders=parse_shopify_orders(shopify_csv),
            shipments=parse_shiprocket_csv(shiprocket_csv),
            settlements=parse_razorpay_settlement_csv(razorpay_csv),
            seller_state="MH",
            recon_date=date(2026, 12, 14),
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        math_err = next(
            ex for ex in summary.exceptions if ex.code == "RAZORPAY_SETTLEMENT_MATH_ERROR"
        )
        self.assertEqual(math_err.severity, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(math_err.bucket, TriageBucket.C)
        self._assert_trial_balance_zero(summary)

    def test_sample_d2c_month_dataset_flags_pending_cod_and_weight_dispute(self) -> None:
        orders = parse_shopify_orders(
            (SAMPLE_DIR / "shopify_orders.csv").read_text(encoding="utf-8"),
            default_date=date(2026, 12, 14),
        )
        shipments = parse_shiprocket_csv(
            (SAMPLE_DIR / "shiprocket_shipments.csv").read_text(encoding="utf-8"),
            default_date=date(2026, 12, 14),
        )
        settlements = parse_razorpay_settlement_csv(
            (SAMPLE_DIR / "razorpay_settlements.csv").read_text(encoding="utf-8"),
            default_date=date(2026, 12, 14),
        )

        summary = reconcile_d2c_sales(
            orders=orders,
            shipments=shipments,
            settlements=settlements,
            seller_state="MH",
            recon_date=date(2026, 12, 14),
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(summary.total_orders, 5)
        self.assertEqual(len(summary.credit_notes), 1)
        self.assertEqual(summary.cod_pending_total, Decimal("1499.00"))
        self.assertEqual(summary.weight_discrepancy_total, Decimal("118.00"))
        self.assertEqual(summary.rounding_drift_total, Decimal("0.02"))
        codes = {ex.code for ex in summary.exceptions}
        self.assertEqual(codes, {"COD_REMITTANCE_PENDING", "SHIPROCKET_WEIGHT_DISCREPANCY"})
        self._assert_trial_balance_zero(summary)

    def test_razorpay_api_payload_paise_adapter_and_ist_date(self) -> None:
        # 2026-12-01 01:00:00 IST == 2026-11-30 19:30:00 UTC -> must map to Dec 1 (IST), not Nov 30!
        api_json = {
            "entity": "collection",
            "count": 1,
            "items": [
                {
                    "entity_id": "pay_API001",
                    "type": "payment",
                    "amount": 199900,
                    "fee": 3998,
                    "tax": 720,
                    "credit": 195182,
                    "debit": 0,
                    "order_receipt": "#1001",
                    "settlement_utr": "RZPAPIUTR01",
                    "settled_at": 1796067000,  # 2026-11-30 19:30:00 UTC == 2026-12-01 01:00:00 IST
                }
            ],
        }
        parsed = parse_razorpay_recon_api_payload(api_json)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0].gross_amount, Decimal("1999.00"))
        self.assertEqual(parsed[0].net_credit, Decimal("1951.82"))
        self.assertEqual(parsed[0].settlement_date, date(2026, 12, 1))

    def test_shiprocket_status_mapping_and_state_iso_aliases(self) -> None:
        csv_text = (
            "Order ID,AWB,Status,Payment Mode,Order Total\n"
            "#1,A1,Delivered,COD,1000\n"
            "#2,A2,RTO Delivered,COD,1000\n"
            "#3,A3,RTO Undelivered,COD,1000\n"
            "#4,A4,Undelivered - NDR,COD,1000\n"
            "#5,A5,Canceled,Prepaid,1000\n"
            "#6,A6,Lost,COD,1000\n"
        )
        rows = parse_shiprocket_csv(csv_text)
        self.assertEqual(
            [r.status for r in rows],
            [
                ShipmentStatus.DELIVERED,
                ShipmentStatus.RTO_DELIVERED,
                ShipmentStatus.RTO_IN_TRANSIT,
                ShipmentStatus.IN_TRANSIT,
                ShipmentStatus.CANCELLED,
                ShipmentStatus.LOST,
            ],
        )
        self.assertEqual(normalize_state_code("OR"), "OD")
        self.assertEqual(normalize_state_code("UT"), "UK")
        self.assertEqual(normalize_state_code("TG"), "TS")
        self.assertEqual(normalize_state_code("CT"), "CG")
        self.assertEqual(normalize_state_code("Dadra and Nagar Haveli and Daman and Diu"), "DN")
        with self.assertRaises(ValueError):
            parse_decimal("NaN")
        with self.assertRaises(ValueError):
            parse_decimal("Infinity")


if __name__ == "__main__":
    unittest.main()
