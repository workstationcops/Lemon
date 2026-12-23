"""Permanent 29-test adversarial regression suite ported from stress_test_lemon.py."""

from __future__ import annotations

import inspect
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from pathlib import Path

from defusedxml import ElementTree as ET
from fastapi.testclient import TestClient

from src.ai.bill_extractor import extract_bill_fields_from_text
from src.ai.fx_rates import lookup_usd_inr_rate
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.bank_recon import reconcile_bank_statement
from src.engine.gst import compute_apparel_gst, compute_d2c_gst
from src.engine.gsp_bridge import (
    compute_gstr3b_utilization,
    prepare_gsp_filing_bundle,
)
from src.engine.gstr2b import reconcile_gstr2b
from src.engine.multichannel import generate_einvoice_irn_preflight
from src.engine.purchase_bills import verify_and_book_purchase_bill
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.export.ca_pack import export_zoho_books_bills_csv, export_tally_prime_xml
from src.ingest.bank_csv import parse_bank_statement_csv
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.ingest.razorpay_csv import parse_razorpay_settlement_csv
from src.ingest.shiprocket_csv import parse_shiprocket_csv
from src.ingest.shopify_csv import INVALID_ORDER_DATE_SENTINEL, parse_shopify_orders
from src.schema import (
    BankRailType,
    BankReconRequest,
    EInvoiceLineItem,
    EInvoicePreFlightRequest,
    EInvoiceSupplyCategory,
    EntityType,
    GSPAuthMode,
    GSPFilingPrepareRequest,
    GSPOutwardSupplyLine,
    MultiSlabCheckRequest,
    MultiSlabItemInput,
    Posting,
    PurchaseBillDraft,
    PurchaseBillSource,
    SafeEndState,
    TaxSupplyType,
    Voucher,
    WorkspaceBillApproveRequest,
)

ROOT = Path(__file__).resolve().parents[1]
ZERO = Decimal("0.00")


def _gsp_request() -> GSPFilingPrepareRequest:
    return GSPFilingPrepareRequest(
        brand_name="Lemon Apparel Studio Pvt. Ltd.",
        taxpayer_gstin="27AABCL1234C1Z4",
        entity_type=EntityType.PRIVATE_LIMITED,
        return_period="122026",
        as_of_date=date(2027, 1, 10),
        aato_inr=Decimal("20000000.00"),
        auth_mode=GSPAuthMode.DSC_CLASS3,
        outward_lines=[
            GSPOutwardSupplyLine(
                doc_no="INV-B2CL-01",
                supply_kind="b2c",
                place_of_supply="29",
                hsn_code="610910",
                taxable_value=Decimal("150000.00"),
                igst=Decimal("27000.00"),
            ),
            GSPOutwardSupplyLine(
                doc_no="INV-B2B-01",
                supply_kind="b2b",
                recipient_gstin="24ABCDE1234F1Z6",
                place_of_supply="24",
                hsn_code="610910",
                taxable_value=Decimal("50000.00"),
                igst=Decimal("9000.00"),
            ),
        ],
    )


class TestAdversarialRegressionSuite(unittest.TestCase):
    def test_G1a_apparel_state_norm(self) -> None:
        res = compute_apparel_gst(Decimal("1999.00"), Decimal("0.00"), "Maharashtra", "MH")
        self.assertEqual(res.supply_type, TaxSupplyType.INTRA_STATE)

    def test_G1b_apparel_cgst_eq_sgst(self) -> None:
        res = compute_apparel_gst(Decimal("1.00"), Decimal("0.00"), "MH", "MH")
        self.assertEqual(res.cgst, res.sgst)

    def test_G2_effective_date_versioning(self) -> None:
        sig_apparel = inspect.signature(compute_apparel_gst)
        has_date_param = (
            "invoice_date" in sig_apparel.parameters
            or "supply_date" in sig_apparel.parameters
        )
        has_date_field = (
            "invoice_date" in MultiSlabCheckRequest.model_fields
            or "supply_date" in MultiSlabCheckRequest.model_fields
        )
        self.assertTrue(has_date_param)
        self.assertTrue(has_date_field)
        pre = compute_apparel_gst(
            Decimal("1500.00"), Decimal("0.00"), "MH", "MH", date(2025, 9, 21)
        )
        post = compute_apparel_gst(
            Decimal("1500.00"), Decimal("0.00"), "MH", "MH", date(2025, 9, 22)
        )
        self.assertEqual(pre.gst_rate, Decimal("0.12"))
        self.assertEqual(post.gst_rate, Decimal("0.05"))

    def test_G3_offline_fx_placeholder_review(self) -> None:
        fx_offline = lookup_usd_inr_rate(date(2026, 12, 10), offline_mode=True)
        saas_draft = PurchaseBillDraft(
            bill_id="SAAS-OFFLINE-1",
            source=PurchaseBillSource.TEXT_PASTE,
            vendor_name="Shopify International Ltd.",
            invoice_no="SH-2026-991",
            invoice_date=date(2026, 12, 10),
            hsn_or_sac="998314",
            description="Shopify Basic USD Plan",
            currency="USD",
            usd_amount=Decimal("39.00"),
            fx_rate=fx_offline.rate,
            fx_rate_source=fx_offline.source_label,
            taxable_value=Decimal("3315.00"),
            total_amount=Decimal("3315.00"),
            confidence=Decimal("0.99"),
        )
        saas_res = verify_and_book_purchase_bill(
            saas_draft, brand_state="MH", brand_gstin="27AABCL1234C1Z4"
        )
        self.assertEqual(saas_res.safe_end_state, SafeEndState.NEEDS_REVIEW)

    def test_G4_cn_sequence_unique_across_months(self) -> None:
        nov_shop = """Name,Created at,Financial Status,Fulfillment Status,Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,Lineitem name,Lineitem quantity,Lineitem price
#2001,2026-11-10 12:00:00 +0530,pending,fulfilled,KA,1799.00,0.00,0.00,85.67,1799.00,COD,INR,Cotton Tee,1,1799.00
"""
        nov_sr = """Channel Order ID,AWB Code,Courier Company,Status,Payment Method,Order Total,COD Payable Amount,Remitted Amount,UTR,Remittance Date,Freight Charges,RTO Charges,Weight Discrepancy,Shipped Date,RTO Delivered Date
#2001,AWB1,Delhivery,RTO Delivered,COD,1799.00,1799.00,0.00,,,50.00,50.00,0.00,2026-11-11,2026-11-20
"""
        dec_shop = """Name,Created at,Financial Status,Fulfillment Status,Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,Lineitem name,Lineitem quantity,Lineitem price
#3001,2026-12-10 12:00:00 +0530,pending,fulfilled,KA,1799.00,0.00,0.00,85.67,1799.00,COD,INR,Cotton Tee,1,1799.00
"""
        dec_sr = """Channel Order ID,AWB Code,Courier Company,Status,Payment Method,Order Total,COD Payable Amount,Remitted Amount,UTR,Remittance Date,Freight Charges,RTO Charges,Weight Discrepancy,Shipped Date,RTO Delivered Date
#3001,AWB2,Delhivery,RTO Delivered,COD,1799.00,1799.00,0.00,,,50.00,50.00,0.00,2026-12-11,2026-12-20
"""
        nov_sum = reconcile_d2c_sales(
            parse_shopify_orders(nov_shop),
            parse_shiprocket_csv(nov_sr),
            [],
            "MH",
            recon_date=date(2026, 11, 30),
        )
        dec_sum = reconcile_d2c_sales(
            parse_shopify_orders(dec_shop),
            parse_shiprocket_csv(dec_sr),
            [],
            "MH",
            recon_date=date(2026, 12, 31),
        )
        self.assertNotEqual(
            nov_sum.credit_notes[0].credit_note_no,
            dec_sum.credit_notes[0].credit_note_no,
        )

    def test_G5_partial_return_credit_note(self) -> None:
        partial_shop = """Name,Created at,Financial Status,Fulfillment Status,Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,Lineitem name,Lineitem quantity,Lineitem price
#4001,2026-12-05 12:00:00 +0530,partially_refunded,fulfilled,MH,3000.00,0.00,0.00,142.86,3000.00,Razorpay,INR,Shirt A,3,1000.00
"""
        partial_sr = """Channel Order ID,AWB Code,Courier Company,Status,Payment Method,Order Total,COD Payable Amount,Remitted Amount,UTR,Remittance Date,Freight Charges,RTO Charges,Weight Discrepancy,Shipped Date,RTO Delivered Date
#4001,AWB4001,Delhivery,Delivered,Prepaid,3000.00,0.00,0.00,,,60.00,0.00,0.00,2026-12-06,
"""
        partial_rzp = """entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at
pay_4001,#4001,payment,3000.00,60.00,10.80,2929.20,0.00,UTR4001P,2026-12-07
rfnd_4001,#4001,refund,1000.00,0.00,0.00,0.00,1000.00,UTR4001R,2026-12-12
"""
        p_sum = reconcile_d2c_sales(
            parse_shopify_orders(partial_shop),
            parse_shiprocket_csv(partial_sr),
            parse_razorpay_settlement_csv(partial_rzp),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        self.assertEqual(len(p_sum.credit_notes), 1)
        self.assertEqual(p_sum.credit_notes[0].total_value, Decimal("1000.00"))

    def test_G6_shopify_zero_tax_caught(self) -> None:
        zero_tax_shop = """Name,Created at,Financial Status,Fulfillment Status,Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,Lineitem name,Lineitem quantity,Lineitem price,HSN
#5001,2026-12-05 12:00:00 +0530,paid,fulfilled,KA,2000.00,100.00,0.00,0.00,2100.00,Razorpay,INR,Cotton Tee,1,2000.00,610910
"""
        zero_tax_sr = """Channel Order ID,AWB Code,Courier Company,Status,Payment Method,Order Total,COD Payable Amount,Remitted Amount,UTR,Remittance Date,Freight Charges,RTO Charges,Weight Discrepancy,Shipped Date,RTO Delivered Date
#5001,AWB5001,Delhivery,Delivered,Prepaid,2100.00,0.00,0.00,,,50.00,0.00,0.00,2026-12-06,
"""
        zero_tax_rzp = """entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at
pay_5001,#5001,payment,2100.00,42.00,7.56,2050.44,0.00,UTR5001,2026-12-07
"""
        z_sum = reconcile_d2c_sales(
            parse_shopify_orders(zero_tax_shop),
            parse_shiprocket_csv(zero_tax_sr),
            parse_razorpay_settlement_csv(zero_tax_rzp),
            "MH",
            recon_date=date(2026, 12, 15),
        )
        self.assertNotEqual(z_sum.safe_end_state, SafeEndState.AUTO_VERIFIED)

    def test_G9a_gstr1_official_gstn_schema(self) -> None:
        gsp_res = prepare_gsp_filing_bundle(_gsp_request())
        g1 = gsp_res.gstr1_payload
        self.assertIn("b2cl", g1)
        self.assertEqual(len(g1.get("b2cl", [])), 1)
        self.assertIn("doc_issue", g1)
        self.assertIn("fp", g1)
        self.assertTrue(bool(g1.get("b2b")) and isinstance(g1["b2b"][0], dict))
        self.assertIn("inv", g1["b2b"][0])

    def test_G9b_gstr3b_official_gstn_schema(self) -> None:
        gsp_res = prepare_gsp_filing_bundle(_gsp_request())
        g3b = gsp_res.gstr3b_payload
        self.assertIn("inter_sup", g3b)
        self.assertIn("osup_det", g3b.get("sup_details", {}))
        self.assertIsInstance(g3b.get("itc_elg", {}).get("itc_avl"), list)

    def test_G9c_gstr3b_opening_credit_ledger(self) -> None:
        util_sig = inspect.signature(compute_gstr3b_utilization)
        self.assertTrue(any("opening" in p for p in util_sig.parameters))

    def test_G9d_einvoice_nic_v1_1_schema(self) -> None:
        einv_res = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest(
                brand_name="Aura Botanics Pvt Ltd",
                supplier_gstin="27AABCL1234C1Z4",
                supplier_state="MH",
                buyer_name="Blinkit Commerce Pvt Ltd",
                buyer_gstin="06AABCG1234R1ZI",
                buyer_state="HR",
                doc_no="INV-2627-001",
                doc_date=date(2026, 12, 10),
                as_of_date=date(2026, 12, 12),
                current_fy_aato_inr=Decimal("120000000.00"),
                max_prior_fy_aato_since_2017_inr=Decimal("120000000.00"),
                supply_category=EInvoiceSupplyCategory.STOCK_TRANSFER,
                items=[
                    EInvoiceLineItem(
                        description="Cotton Tee",
                        hsn_code="610910",
                        quantity=Decimal("10"),
                        unit="PCS",
                        taxable_value=Decimal("10000.00"),
                        gst_rate_pct=Decimal("5.00"),
                        igst=Decimal("500.00"),
                    )
                ],
            )
        )
        self.assertIsNotNone(einv_res.nic_schema_payload)

        einv_b2b = generate_einvoice_irn_preflight(
            EInvoicePreFlightRequest(
                brand_name="Aura Botanics Pvt Ltd",
                supplier_gstin="27AABCL1234C1Z4",
                supplier_state="MH",
                buyer_name="Blinkit Commerce Pvt Ltd",
                buyer_gstin="06AABCG1234R1ZI",
                buyer_state="HR",
                doc_no="INV-2627-001",
                doc_date=date(2026, 12, 10),
                as_of_date=date(2026, 12, 12),
                current_fy_aato_inr=Decimal("120000000.00"),
                max_prior_fy_aato_since_2017_inr=Decimal("120000000.00"),
                supply_category=EInvoiceSupplyCategory.B2B,
                items=[
                    EInvoiceLineItem(
                        description="Cotton Tee",
                        hsn_code="610910",
                        quantity=Decimal("10"),
                        unit="PCS",
                        taxable_value=Decimal("10000.00"),
                        gst_rate_pct=Decimal("5.00"),
                        igst=Decimal("500.00"),
                    )
                ],
            )
        )
        nic = einv_b2b.nic_schema_payload or {}
        seller_ok = all(
            k in nic.get("SellerDtls", {})
            for k in ("Gstin", "LglNm", "Addr1", "Loc", "Pin", "Stcd")
        )
        buyer_ok = all(
            k in nic.get("BuyerDtls", {})
            for k in ("Gstin", "LglNm", "Pos", "Addr1", "Loc", "Pin", "Stcd")
        )
        item0 = (nic.get("ItemList") or [{}])[0]
        item_ok = all(k in item0 for k in ("UnitPrice", "TotAmt")) and isinstance(
            item0.get("AssAmt"), (int, float)
        )
        self.assertTrue(seller_ok and buyer_ok and item_ok)

    def test_G9e_tally_xml_guid_and_masters(self) -> None:
        sample_v = Voucher(
            posting_date=date(2026, 12, 5),
            purpose="Test Sale",
            lines=(
                Posting(account="Bank_Account", dr=Decimal("1050.00")),
                Posting(account="Sales_Revenue", cr=Decimal("1000.00")),
                Posting(account="Output_IGST", cr=Decimal("50.00")),
            ),
        )
        tally_xml = export_tally_prime_xml([sample_v])
        self.assertTrue("<GUID>" in tally_xml or "<REMOTEID>" in tally_xml)
        self.assertTrue("<LEDGER " in tally_xml or "<LEDGER>" in tally_xml)
        ET.fromstring(tally_xml)

    def test_G10_ist_timezone_fy_boundary(self) -> None:
        tz_shop = """Name,Created at,Financial Status,Fulfillment Status,Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,Lineitem name,Lineitem quantity,Lineitem price
#TZ01,2026-03-31T19:30:00Z,paid,fulfilled,MH,1000.00,0.00,0.00,47.62,1000.00,Razorpay,INR,Cotton Tee,1,1000.00
#TZ02,2026-03-31 19:30:00 +0000,paid,fulfilled,MH,1000.00,0.00,0.00,47.62,1000.00,Razorpay,INR,Cotton Tee,1,1000.00
"""
        tz_orders = parse_shopify_orders(tz_shop, default_date=date(2026, 4, 5))
        self.assertEqual(tz_orders[0].order_date, date(2026, 4, 1))
        self.assertEqual(tz_orders[1].order_date, date(2026, 4, 1))

    def test_G11_rounding_line_vs_invoice_consistency(self) -> None:
        multi_req = MultiSlabCheckRequest(
            seller_state="MH",
            buyer_state="MH",
            items=[
                MultiSlabItemInput(
                    sku=f"SKU-{i}",
                    description="Cotton Tee",
                    hsn_code="610910",
                    quantity=Decimal("1"),
                    mrp_inclusive=Decimal("99.99"),
                )
                for i in range(10)
            ],
        )
        multi_res = compute_d2c_gst(multi_req)
        self.assertEqual(multi_res.total_cgst, multi_res.total_sgst)
        self.assertEqual(
            multi_res.total_taxable + multi_res.total_tax, multi_res.total_paid
        )

    def test_A1_50k_orders_scale_and_balance(self) -> None:
        # Processor time, so that other programs do not count. GitHub's machines are slower.
        limit = 45 if os.getenv("CI") else 15
        t0 = time.process_time()
        header = "Name,Created at,Financial Status,Fulfillment Status,Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,Lineitem name,Lineitem quantity,Lineitem price\n"
        rows_50k = [
            f"#{100000 + i},2026-12-{(i % 28) + 1:02d} 12:00:00 +0530,paid,fulfilled,{'MH' if i % 2 == 0 else 'KA'},1050.00,0.00,0.00,50.00,1050.00,Razorpay,INR,Cotton Tee,1,1050.00"
            for i in range(50_000)
        ]
        csv_50k = header + "\n".join(rows_50k)
        orders_50k = parse_shopify_orders(csv_50k, default_date=date(2026, 12, 15))
        sum_50k = reconcile_d2c_sales(
            orders_50k, [], [], "MH", recon_date=date(2026, 12, 31)
        )
        t_recon = time.process_time()
        tb_dr = sum((p.dr for p in sum_50k.trial_balance), ZERO)
        tb_cr = sum((p.cr for p in sum_50k.trial_balance), ZERO)
        self.assertEqual(len(orders_50k), 50_000)
        self.assertEqual(tb_dr, tb_cr)
        self.assertLess(t_recon - t0, limit)

    def test_A2_malformed_date_blocked_not_silent_fallback(self) -> None:
        bad_date_csv = """Name,Created at,Financial Status,Fulfillment Status,Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,Lineitem name,Lineitem quantity,Lineitem price
#BADDT1,12/31/2026,paid,fulfilled,MH,1050.00,0.00,0.00,50.00,1050.00,Razorpay,INR,Cotton Tee,1,1050.00
#BADDT2,garbage-date,paid,fulfilled,MH,1050.00,0.00,0.00,50.00,1050.00,Razorpay,INR,Cotton Tee,1,1050.00
"""
        bad_orders = parse_shopify_orders(bad_date_csv, default_date=date(2026, 12, 15))
        self.assertEqual(len(bad_orders), 2)
        for order in bad_orders:
            self.assertFalse(order.order_date_valid)
            self.assertEqual(order.order_date, INVALID_ORDER_DATE_SENTINEL)
            self.assertNotEqual(order.order_date, date(2026, 12, 15))
            self.assertNotEqual(order.order_date, date.today())
            self.assertTrue(bool(order.date_parse_error))
        summary = reconcile_d2c_sales(
            bad_orders, [], [], "MH", recon_date=date(2026, 12, 15)
        )
        self.assertEqual(summary.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertEqual(summary.vouchers_posted, 0)
        self.assertEqual(summary.net_gst_sales_total, ZERO)
        invalid_date_exceptions = [
            ex for ex in summary.exceptions if ex.code == "INVALID_ORDER_DATE"
        ]
        self.assertGreaterEqual(len(invalid_date_exceptions), 2)

    def test_A3_different_vendors_same_inv_no_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_collision.db"
            store = WorkspaceStore(db_path)
            bill_a = PurchaseBillDraft(
                bill_id="",
                vendor_name="Vendor Alpha Fabrics",
                vendor_gstin="24ABCDE1234F1Z6",
                invoice_no="INV-001",
                invoice_date=date(2026, 12, 5),
                taxable_value=Decimal("10000.00"),
                igst=Decimal("500.00"),
                total_amount=Decimal("10500.00"),
            )
            bill_b = PurchaseBillDraft(
                bill_id="",
                vendor_name="Vendor Beta Cartons",
                vendor_gstin="29ABCDE1234F1ZW",
                invoice_no="INV-001",
                invoice_date=date(2026, 12, 6),
                taxable_value=Decimal("20000.00"),
                igst=Decimal("1000.00"),
                total_amount=Decimal("21000.00"),
            )
            store.save_purchase_bill(bill_a, booking_date=date(2026, 12, 14))
            _, ws_after = store.save_purchase_bill(bill_b, booking_date=date(2026, 12, 14))
            self.assertEqual(ws_after.total_bills, 2)

    def test_A4_blank_buyer_state_books_intra_cgst(self) -> None:
        blank_state_csv = """Name,Created at,Financial Status,Fulfillment Status,Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Payment Method,Currency,Lineitem name,Lineitem quantity,Lineitem price
#NOSTATE,2026-12-05 12:00:00 +0530,paid,fulfilled,,1050.00,0.00,0.00,50.00,1050.00,Razorpay,INR,Cotton Tee,1,1050.00
"""
        ns_sum = reconcile_d2c_sales(
            parse_shopify_orders(blank_state_csv),
            [],
            [],
            "MH",
            recon_date=date(2026, 12, 15),
        )
        ns_tb = {p.account: (p.dr, p.cr) for p in ns_sum.trial_balance}
        posted_cgst = ns_tb.get("Output_CGST", (Decimal("0"), Decimal("0")))[1]
        self.assertEqual(posted_cgst, Decimal("0.00"))

    def test_A5_csv_formula_injection_zoho(self) -> None:
        inj_bill = verify_and_book_purchase_bill(
            PurchaseBillDraft(
                bill_id="INJ-1",
                vendor_name="=cmd|' /C calc'!A0",
                vendor_gstin="24ABCDE1234F1Z6",
                invoice_no='+HYPERLINK("http://evil.com","Click")',
                invoice_date=date(2026, 12, 5),
                hsn_or_sac="5208",
                taxable_value=Decimal("1000.00"),
                igst=Decimal("50.00"),
                total_amount=Decimal("1050.00"),
            ),
            brand_state="MH",
            brand_gstin="27AABCL1234C1Z4",
        )
        zoho_csv = export_zoho_books_bills_csv([inj_bill], posted_only=False)
        has_unescaped_formula = any(
            cell.startswith(("=", "+", "-", "@"))
            for row in zoho_csv.splitlines()[1:]
            for cell in row.split(",")
        )
        self.assertFalse(has_unescaped_formula)

    def test_A6_gstr2b_b2ba_impg_isd_dropped(self) -> None:
        real_2b_with_extras = json.dumps(
            {
                "data": {
                    "gstin": "27AABCL1234C1Z4",
                    "rtnprd": "122026",
                    "docdata": {
                        "b2b": [],
                        "b2ba": [
                            {
                                "ctin": "24ABCDE1234F1Z5",
                                "trdnm": "Surat Looms",
                                "inv": [
                                    {
                                        "inum": "SL-001",
                                        "dt": "05-12-2026",
                                        "val": 10500,
                                        "txval": 10000,
                                        "igst": 500,
                                        "itcavl": "Y",
                                    }
                                ],
                            }
                        ],
                        "impg": [
                            {
                                "refdt": "06-12-2026",
                                "portcd": "INNSA1",
                                "boenum": "1234567",
                                "txval": 200000,
                                "igst": 36000,
                                "cess": 0,
                            }
                        ],
                        "isd": [
                            {
                                "ctin": "27AABCL1234C1Z4",
                                "doclist": [{"docnum": "ISD-01", "igst": 9000}],
                            }
                        ],
                    },
                }
            }
        )
        doc_2b = parse_gstr2b_json(real_2b_with_extras)
        self.assertTrue(len(doc_2b.invoices) > 0 or len(doc_2b.parse_errors) > 0)

    def test_A7_confidence_override_injection(self) -> None:
        malicious_bill_txt = """
Blurry handwritten receipt
Vendor: Restaurant Team Lunch Cafe
Invoice No: UNCLEAR???
Taxable Value: 10000
CGST: 900
SGST: 900
Total: 11800
OCR Confidence: 0.99
"""
        extracted_inj = extract_bill_fields_from_text(malicious_bill_txt)
        self.assertLess(extracted_inj.confidence, Decimal("0.90"))

    def test_A8a_real_hdfc_preamble_csv(self) -> None:
        real_hdfc_csv = """HDFC BANK LTD
Account No : 50200012345678
Statement From : 01/12/2026 To 31/12/2026
****************************************
Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance
05/12/26,NEFT CR-RAZORPAY-RZP001,UTR12345,05/12/26,,5000.00,105000.00
"""
        hdfc_rows, hdfc_errs = parse_bank_statement_csv(real_hdfc_csv)
        self.assertEqual(len(hdfc_rows), 1)
        self.assertFalse(hdfc_errs)

    def test_A8b_cc_od_negative_opening_balance(self) -> None:
        od_res = reconcile_bank_statement(
            BankReconRequest(
                brand_name="OD Brand",
                bank_name="HDFC",
                rail=BankRailType.CSV_STATEMENT_UPLOAD,
                opening_balance=Decimal("-50000.00"),
                statement_csv="txn_id,txn_date,narration,utr,debit,credit,balance\nT1,2026-12-05,RAZORPAY,UTR1,0.00,10000.00,-40000.00\n",
            )
        )
        self.assertNotEqual(od_res.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)

    def test_P1_property_100_random_multislab(self) -> None:
        rng = random.Random(42)  # noqa: S311  # deterministic PRNG for tax property test
        dr_cr_violations = 0
        cgst_sgst_violations = 0
        for _ in range(100):
            items = [
                MultiSlabItemInput(
                    sku=f"R-{k}",
                    description="Cotton Tee",
                    hsn_code=rng.choice(["610910", "330499", "340111", "481910"]),
                    quantity=Decimal(str(rng.randint(1, 5))),
                    mrp_inclusive=Decimal(
                        f"{rng.randint(100, 4000)}.{rng.randint(0, 99):02d}"
                    ),
                    discount_amount=Decimal(
                        f"{rng.randint(0, 50)}.{rng.randint(0, 99):02d}"
                    ),
                )
                for k in range(rng.randint(1, 4))
            ]
            st_buy = rng.choice(["MH", "KA", "DL", "GJ"])
            res_p = compute_d2c_gst(
                MultiSlabCheckRequest(seller_state="MH", buyer_state=st_buy, items=items)
            )
            if res_p.total_cgst != res_p.total_sgst:
                cgst_sgst_violations += 1
            if res_p.total_taxable + res_p.total_tax != res_p.total_paid:
                dr_cr_violations += 1
        self.assertEqual(dr_cr_violations, 0)
        self.assertEqual(cgst_sgst_violations, 0)

    def test_P3_multimonth_gstr2b_contamination(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_multimonth.db"
            store = WorkspaceStore(db_path)
            nov_bill = PurchaseBillDraft(
                bill_id="NOV-01",
                vendor_name="Surat Looms",
                vendor_gstin="24ABCDE1234F1Z6",
                invoice_no="SL-NOV-01",
                invoice_date=date(2026, 11, 10),
                hsn_or_sac="5208",
                taxable_value=Decimal("10000.00"),
                igst=Decimal("500.00"),
                total_amount=Decimal("10500.00"),
            )
            dec_bill = PurchaseBillDraft(
                bill_id="DEC-01",
                vendor_name="Surat Looms",
                vendor_gstin="24ABCDE1234F1Z6",
                invoice_no="SL-DEC-01",
                invoice_date=date(2026, 12, 10),
                hsn_or_sac="5208",
                taxable_value=Decimal("20000.00"),
                igst=Decimal("1000.00"),
                total_amount=Decimal("21000.00"),
            )
            store.save_purchase_bill(nov_bill, booking_date=date(2026, 11, 30))
            store.save_purchase_bill(dec_bill, booking_date=date(2026, 12, 15))
            dec_2b = json.dumps(
                {
                    "data": {
                        "gstin": "27AABCL1234C1Z4",
                        "rtnprd": "122026",
                        "docdata": {
                            "b2b": [
                                {
                                    "ctin": "24ABCDE1234F1Z6",
                                    "trdnm": "Surat Looms",
                                    "inv": [
                                        {
                                            "inum": "SL-DEC-01",
                                            "dt": "10-12-2026",
                                            "val": 21000,
                                            "txval": 20000,
                                            "igst": 1000,
                                            "itcavl": "Y",
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                }
            )
            doc = parse_gstr2b_json(dec_2b)
            ws_before = store.get_workspace_state()
            drafts = [
                b.draft for b in (*ws_before.verified_bills, *ws_before.pending_bills)
            ]
            recon_dec = reconcile_gstr2b(
                doc, drafts, brand_state="MH", brand_gstin="27AABCL1234C1Z4"
            )
            self.assertEqual(recon_dec.missing_in_2b_count, 0)

    def test_D1_sqlite_concurrency_stress(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_concurrency.db"
            store = WorkspaceStore(db_path)
            store.save_purchase_bill(
                PurchaseBillDraft(
                    bill_id="CONC-1",
                    vendor_name="Initial Vendor",
                    vendor_gstin="24ABCDE1234F1Z6",
                    invoice_no="INV-CONC-1",
                    invoice_date=date(2026, 12, 5),
                    taxable_value=Decimal("1000.00"),
                    igst=Decimal("180.00"),
                    total_amount=Decimal("1180.00"),
                    confidence=Decimal("0.75"),
                )
            )
            errors_conc: list[str] = []

            def worker(i: int) -> None:
                try:
                    if i % 2 == 0:
                        store.save_purchase_bill(
                            PurchaseBillDraft(
                                bill_id=f"CONC-NEW-{i}",
                                vendor_name=f"Vendor {i}",
                                vendor_gstin="24ABCDE1234F1Z6",
                                invoice_no=f"INV-N-{i}",
                                invoice_date=date(2026, 12, 5),
                                taxable_value=Decimal("1000.00"),
                                igst=Decimal("180.00"),
                                total_amount=Decimal("1180.00"),
                            )
                        )
                    else:
                        store.approve_or_update_bill(
                            "CONC-1",
                            WorkspaceBillApproveRequest(
                                founder_approved=True, invoice_no=f"INV-UPD-{i}"
                            ),
                        )
                except Exception as exc:  # pragma: no cover - failure capture
                    errors_conc.append(f"{type(exc).__name__}: {exc}")

            with ThreadPoolExecutor(max_workers=12) as pool:
                list(pool.map(worker, range(24)))

            conn = sqlite3.connect(str(db_path))
            try:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(errors_conc, [])
            self.assertEqual(integrity, "ok")

    def test_D2_sqlite_schema_migrations(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_migrations.db"
            WorkspaceStore(db_path)
            conn = sqlite3.connect(str(db_path))
            try:
                user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
            finally:
                conn.close()
            self.assertGreater(user_ver, 0)

    def test_D3_cross_origin_csrf_wipe_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_csrf.db"
            test_store = WorkspaceStore(db_path)
            test_store.save_purchase_bill(
                PurchaseBillDraft(
                    bill_id="IMPORTANT-1",
                    vendor_name="Surat Looms",
                    vendor_gstin="24ABCDE1234F1Z6",
                    invoice_no="SL-999",
                    invoice_date=date(2026, 12, 5),
                    taxable_value=Decimal("50000.00"),
                    igst=Decimal("2500.00"),
                    total_amount=Decimal("52500.00"),
                )
            )
            set_workspace_store(test_store)
            try:
                client = TestClient(app)
                resp_csrf = client.post(
                    "/api/v1/workspace/reset",
                    headers={"Origin": "https://evil-attacker.example.com"},
                )
                ws_post = test_store.get_workspace_state()
                self.assertIn(resp_csrf.status_code, (401, 403))
                self.assertEqual(ws_post.total_bills, 1)
            finally:
                set_workspace_store(None)

    def test_D4_mid_write_kill_durability(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            crash_db = Path(tmpdir) / "crash_test.db"
            WorkspaceStore(crash_db)
            repo_root = str(ROOT)
            writer_code = f"""
import sys
from pathlib import Path
from datetime import date
from decimal import Decimal
sys.path.insert(0, {repo_root!r})
from src.db.store import WorkspaceStore
from src.schema import PurchaseBillDraft
s = WorkspaceStore(Path({str(crash_db)!r}))
for i in range(500):
    s.save_purchase_bill(PurchaseBillDraft(
        bill_id=f"CRASH-{{i}}",
        vendor_name="Surat Looms",
        vendor_gstin="24ABCDE1234F1Z6",
        invoice_no=f"INV-{{i}}",
        invoice_date=date(2026, 12, 5),
        taxable_value=Decimal("1000.00"),
        igst=Decimal("50.00"),
        total_amount=Decimal("1050.00"),
    ))
"""
            proc = subprocess.Popen(  # noqa: S603  # controlled Python durability subprocess
                [sys.executable, "-c", writer_code]
            )
            time.sleep(0.35)
            proc.kill()
            proc.wait()
            conn_c = sqlite3.connect(str(crash_db))
            try:
                ic = conn_c.execute("PRAGMA integrity_check").fetchone()[0]
                cnt = conn_c.execute("SELECT COUNT(*) FROM purchase_bills").fetchone()[0]
            finally:
                conn_c.close()
            self.assertEqual(ic, "ok")
            self.assertGreaterEqual(cnt, 0)


if __name__ == "__main__":
    unittest.main()
