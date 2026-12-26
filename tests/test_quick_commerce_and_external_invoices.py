"""Unit & API tests for Blinkit, Zepto, Meesho, Nykaa readers & External GST Invoice App files."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.deps import set_workspace_store
from src.api.main import app
from src.db.store import WorkspaceStore
from src.engine.gst import compute_gstin_checksum_char
from src.ingest.external_invoices_csv import parse_external_invoices_csv
from src.ingest.quick_commerce_csv import (
    parse_blinkit_sales_csv,
    parse_blinkit_settlement_csv,
    parse_meesho_sales_csv,
    parse_nykaa_sales_csv,
)
from src.schema import (
    BrandProfileUpdateRequest,
    ExternalInvoiceApp,
    SafeEndState,
    SalesChannel,
)
from tests.ship_builders import shipment, shiprocket_csv, shopify_csv, shopify_order


def _gstin(state: str, pan: str, entity: str = "1") -> str:
    prefix = f"{state}{pan}{entity}Z"
    return prefix + compute_gstin_checksum_char(prefix)


BRAND_GSTIN = "27AABCL1234C1Z4"
BLINKIT_GSTIN = _gstin("06", "AAACH7890A", "1")
ZEPTO_GSTIN = _gstin("27", "AABCK4321D", "1")
NYKAA_B2B_GSTIN = _gstin("27", "AABCN5678E", "1")


def _csrf_headers(client: TestClient) -> dict[str, str]:
    resp = client.get("/api/v1/health")
    token = resp.cookies.get("lemon_csrf", "")
    return {"X-Lemon-CSRF": token} if token else {}


class QuickCommerceAndExternalInvoiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.store = WorkspaceStore(self.tmp_path / "qc_ext.db")
        self.store.update_brand_profile(
            BrandProfileUpdateRequest(
                brand_name="Kaya Glow D2C",
                brand_state="MH",
                brand_gstin=BRAND_GSTIN,
                prior_fy_turnover_inr=Decimal("30000000.00"),
            )
        )
        set_workspace_store(self.store)
        self.client = TestClient(app)
        self.headers = _csrf_headers(self.client)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_blinkit_b2b_po_rtv_and_settlement(self) -> None:
        sales_csv = "\n".join(
            [
                "Blinkit Vendor GST Sales Report — December 2026",
                "PO Number,Invoice Number,Invoice Date,Buyer GSTIN,Ship From State,Ship To State,Transaction Type,SKU,HSN Code,Quantity,Taxable Value,IGST,CGST,SGST,Invoice Amount,Short Receipt,Credit Note No,Credit Note Date",
                f"BLK-PO-901,INV-BLK-001,2026-12-04,{BLINKIT_GSTIN},MH,HR,Sale,SERUM-30ML,33049910,100,10000.00,1800.00,0.00,0.00,11800.00,200.00,,",
                f"BLK-PO-901,INV-BLK-001,2026-12-12,{BLINKIT_GSTIN},MH,HR,RTV,SERUM-30ML,33049910,10,1000.00,180.00,0.00,0.00,1180.00,0.00,CN-BLK-001,2026-12-12",
            ]
        )
        settle_csv = "\n".join(
            [
                "UTR Number,Payment Date,PO Number,Invoice Number,Gross Amount,Shortage Deduction,Net Payout",
                "UTRBLK261220,2026-12-20,BLK-PO-901,INV-BLK-001,10620.00,200.00,10420.00",
            ]
        )
        parsed = parse_blinkit_sales_csv(sales_csv)
        self.assertEqual(parsed.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(parsed.net_taxable_value, Decimal("9000.00"))
        self.assertEqual(parsed.net_igst, Decimal("1620.00"))
        self.assertEqual(parsed.short_receipt_total, Decimal("200.00"))

        settle = parse_blinkit_settlement_csv(settle_csv)
        self.assertEqual(settle.total_bank_settlement, Decimal("10420.00"))

        # Import via API and verify persisted marketplace run
        resp = self.client.post(
            "/api/v1/multichannel/import-csv",
            json={
                "channel": "blinkit_b2b_po",
                "tax_report_csv": sales_csv,
                "settlement_csv": settle_csv,
                "seller_state": "MH",
                "seller_gstin": BRAND_GSTIN,
                "return_period": "122026",
            },
            headers=self.headers,
        )
        self.assertIn(resp.status_code, (200, 422), resp.text)
        data = resp.json().get("result") or resp.json()
        self.assertEqual(data["channel"], "blinkit_b2b_po")
        self.assertEqual(data["invoices_included"], 2)
        # PO short receipt Rs 200 is caught cleanly as needs_review (never silently dropped)
        self.assertTrue(
            any(e["code"] == "QCOMM_PO_SHORT_RECEIPT_DEDUCTION" for e in data.get("exceptions", []))
        )

    def test_02_zepto_meesho_and_nykaa_readers(self) -> None:
        # Zepto B2B PO (intra-state MH -> MH CGST+SGST)
        zepto_csv = "\n".join(
            [
                "PO Number,Invoice Number,Invoice Date,Zepto GSTIN,Ship From State,Ship To State,Transaction Type,SKU,HSN Code,Quantity,Taxable Value,CGST,SGST,IGST,Invoice Amount",
                f"ZEP-PO-101,INV-ZEP-001,2026-12-08,{ZEPTO_GSTIN},MH,MH,Invoice,TONER-100,33049990,50,5000.00,450.00,450.00,0.00,5900.00",
            ]
        )
        rz = self.client.post(
            "/api/v1/multichannel/import-csv",
            json={
                "channel": "zepto_b2b_po",
                "tax_report_csv": zepto_csv,
                "seller_state": "MH",
                "seller_gstin": BRAND_GSTIN,
                "return_period": "122026",
            },
            headers=self.headers,
        )
        self.assertEqual(rz.status_code, 200, rz.text)
        self.assertEqual(rz.json()["safe_end_state"], SafeEndState.AUTO_VERIFIED.value)

        # Meesho ECO (0.5% TCS + Return + Cancelled skipped)
        meesho_csv = "\n".join(
            [
                "Sub Order No,Invoice Number,Order Date,Order Status,End Customer State,SKU,HSN Code,Quantity,Total Taxable Sale Value,GST Rate,CGST,SGST,IGST,Total Invoice Value,TCS Amount",
                "MEE-1001,MSH-INV-01,2026-12-03,Delivered,KA,KURTA-01,61091000,1,1000.00,5,0.00,0.00,50.00,1050.00,5.00",
                "MEE-1002,MSH-INV-02,2026-12-04,Cancelled,MH,KURTA-01,61091000,1,1000.00,5,25.00,25.00,0.00,1050.00,0.00",
                "MEE-1003,MSH-INV-03,2026-12-10,RTO,KA,KURTA-01,61091000,1,200.00,5,0.00,0.00,10.00,210.00,-1.00",
            ]
        )
        parsed_m = parse_meesho_sales_csv(meesho_csv)
        self.assertEqual(parsed_m.cancelled_rows_skipped, 1)
        self.assertEqual(parsed_m.net_taxable_value, Decimal("800.00"))
        self.assertEqual(parsed_m.net_igst, Decimal("40.00"))

        rm = self.client.post(
            "/api/v1/multichannel/import-csv",
            json={
                "channel": "meesho",
                "tax_report_csv": meesho_csv,
                "seller_state": "MH",
                "seller_gstin": BRAND_GSTIN,
                "return_period": "122026",
            },
            headers=self.headers,
        )
        self.assertEqual(rm.status_code, 200, rm.text)

        # Nykaa auto-detects both B2B PO (with buyer GSTIN) and ECO (without buyer GSTIN)
        nykaa_b2b_csv = "\n".join(
            [
                "PO Number,Invoice Number,Invoice Date,Nykaa GSTIN,Ship From State,Ship To State,Transaction Type,SKU,HSN Code,Quantity,Taxable Value,CGST,SGST,IGST,Invoice Amount",
                f"NYK-PO-22,INV-NYK-22,2026-12-09,{NYKAA_B2B_GSTIN},MH,MH,Sale,LIP-01,33041000,40,4000.00,360.00,360.00,0.00,4720.00",
            ]
        )
        rn = self.client.post(
            "/api/v1/multichannel/import-csv",
            json={
                "channel": "nykaa",
                "tax_report_csv": nykaa_b2b_csv,
                "seller_state": "MH",
                "seller_gstin": BRAND_GSTIN,
                "return_period": "122026",
            },
            headers=self.headers,
        )
        self.assertEqual(rn.status_code, 200, rn.text)
        runs = self.store.list_marketplace_sales_runs(return_period="122026")
        channels_saved = {r.channel for r in runs}
        self.assertTrue(
            {
                SalesChannel.BLINKIT_B2B_PO,
                SalesChannel.ZEPTO_B2B_PO,
                SalesChannel.MEESHO,
                SalesChannel.NYKAA,
            }.issuperset(channels_saved)
        )
        self.assertIn(SalesChannel.ZEPTO_B2B_PO, channels_saved)
        self.assertIn(SalesChannel.MEESHO, channels_saved)
        self.assertIn(SalesChannel.NYKAA, channels_saved)

    def test_03_external_gst_invoice_apps_override_gstr1_numbers_and_reverse_order(self) -> None:
        # 1. Upload Unicommerce invoice file FIRST (before Shopify orders!)
        unicommerce_csv = "\n".join(
            [
                "Display Order Code,Invoice Code,Invoice Created,Return Invoice Code,Return Invoice Date,Customer GSTIN,Invoice Total",
                f"#2001,UNI/26-27/0412,2026-12-05,,,{ZEPTO_GSTIN},1050.00",
                "#2002,UNI/26-27/0413,2026-12-06,CN-UNI-009,2026-12-15,,1050.00",
            ]
        )
        ext_resp = self.client.post(
            "/api/v1/workspace/sales/external-invoices",
            json={"csv_text": unicommerce_csv, "filename": "unicommerce_dec_2026.csv"},
            headers=self.headers,
        )
        self.assertEqual(ext_resp.status_code, 200, ext_resp.text)
        ext_body = ext_resp.json()
        self.assertEqual(ext_body["detected_app"], ExternalInvoiceApp.UNICOMMERCE.value)
        self.assertEqual(ext_body["mappings_saved"], 2)

        # 2. Now upload Shopify orders (#2001 B2B + #2002 refunded B2C)
        orders_csv = shopify_csv(
            shopify_order(
                "#2001",
                "2026-12-05 10:00:00 +0530",
                total="1050.00",
                taxes="50.00",
                state="MH",
                Notes=f"GSTIN: {ZEPTO_GSTIN}",
            )
            + shopify_order(
                "#2002",
                "2026-12-06 11:00:00 +0530",
                total="1050.00",
                taxes="50.00",
                state="KA",
                status="refunded",
                Refunded_Amount="1050.00",
            )
        )
        ships_csv = shiprocket_csv(
            [
                shipment("#2001", "1050.00", status="Delivered", shipped="2026-12-05"),
                shipment(
                    "#2002",
                    "1050.00",
                    status="RTO Delivered",
                    shipped="2026-12-06",
                    RTO_Delivered_Date="2026-12-15",
                ),
            ]
        )
        recon_resp = self.client.post(
            "/api/v1/workspace/sales/save",
            json={
                "shopify_csv": orders_csv,
                "shiprocket_csv": ships_csv,
                "seller_state": "MH",
                "return_period": "122026",
            },
            headers=self.headers,
        )
        self.assertIn(recon_resp.status_code, (200, 422), recon_resp.text)

        # 3. Verify GSTR-1 lines & Credit Notes carry 100% exact Unicommerce invoice & CN numbers
        month = next(
            (m for m in self.store.list_sales_months() if m.return_period == "122026"),
            None,
        )
        self.assertIsNotNone(month)
        assert month is not None
        gstr1_invs = {line.invoice_number or line.doc_no for line in month.outward_lines}
        self.assertIn("UNI/26-27/0412", gstr1_invs)
        self.assertIn("UNI/26-27/0413", gstr1_invs)

        credit_notes, _ = self.store.list_credit_notes_for_month("122026")
        cn_nos = {cn.credit_note_no for cn in credit_notes}
        self.assertIn("CN-UNI-009", cn_nos)
        cn_match = next(cn for cn in credit_notes if cn.credit_note_no == "CN-UNI-009")
        self.assertEqual(cn_match.invoice_number, "UNI/26-27/0413")
        self.assertEqual(cn_match.credit_note_date, date(2026, 12, 15))

    def test_04_easyecom_shopify_app_detection_and_duplicate_invoice_hard_block(self) -> None:
        easyecom_csv = "\n".join(
            [
                "Reference Code,Invoice Number,Invoice Date,Invoice Total",
                "#3001,EE-2627-101,2026-12-03,1200.00",
            ]
        )
        ee = parse_external_invoices_csv(easyecom_csv, filename="easyecom_register.csv")
        self.assertEqual(ee.detected_app, ExternalInvoiceApp.EASYECOM)
        self.assertEqual(ee.safe_end_state, SafeEndState.AUTO_VERIFIED)

        shopify_app_csv = "\n".join(
            [
                "Order Name,GST Invoice No,GST Invoice Date,Invoice Total",
                "#4001,GST-2627-001,2026-12-03,1200.00",
            ]
        )
        sa = parse_external_invoices_csv(shopify_app_csv, filename="shopify_gst_invoice.csv")
        self.assertEqual(sa.detected_app, ExternalInvoiceApp.SHOPIFY_INVOICE_APP)

        # Duplicate invoice number across two different orders -> hard integrity block!
        dup_csv = "\n".join(
            [
                "Order Name,GST Invoice No,GST Invoice Date",
                "#5001,DUP-INV-999,2026-12-04",
                "#5002,DUP-INV-999,2026-12-05",
            ]
        )
        dup = parse_external_invoices_csv(dup_csv)
        self.assertEqual(dup.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertTrue(any(e.code == "DUPLICATE_EXTERNAL_INVOICE_NO" for e in dup.exceptions))


    # -- real portal formats ------------------------------------------------------------------

    MEESHO_SALES = (
        "identifier,sup_name,gstin,sub_order_num,order_date,hsn_code,quantity,gst_rate,"
        "total_taxable_sale_value,tax_amount,total_invoice_value,taxable_shipping,"
        "end_customer_state_new"
    )

    def _import(self, channel: str, csv_text: str) -> dict:
        resp = self.client.post(
            "/api/v1/multichannel/import-csv",
            json={"channel": channel, "tax_report_csv": csv_text, "return_period": "122026"},
            headers=self.headers,
        )
        self.assertIn(resp.status_code, (200, 422), resp.text)
        return resp.json().get("result") or resp.json()

    def test_05_meesho_gst_report_and_its_separate_returns_file(self) -> None:
        sales = "\n".join(
            [
                self.MEESHO_SALES,
                f"a,Kaya,{BRAND_GSTIN},1111_1,2026-11-29,6109,1,5,400.00,20.00,420.00,0,Maharashtra",
                f"a,Kaya,{BRAND_GSTIN},1112_1,2026-12-04,6109,1,5,600.00,30.00,630.00,0,Karnataka",
            ]
        )
        returns = "\n".join(
            [
                self.MEESHO_SALES.replace("order_date", "order_date,cancel_return_date"),
                f"a,Kaya,{BRAND_GSTIN},1112_1,2026-12-04,2026-12-20,6109,1,5,600.00,30.00,630.00,0,Karnataka",
            ]
        )
        parsed = parse_meesho_sales_csv(sales)
        self.assertEqual((parsed.net_cgst, parsed.net_sgst, parsed.net_igst),
                         (Decimal("10.00"), Decimal("10.00"), Decimal("30.00")))
        # Placed on 29 November, delivered and reported in December.
        self.assertEqual({r.invoice_date.month for r in parsed.rows}, {12})
        self.assertIn("counted in December 2026", parsed.warnings[0])

        back = parse_meesho_sales_csv(returns)
        self.assertEqual((back.sale_rows, back.return_rows), (0, 1))
        self.assertEqual(back.net_taxable_value, Decimal("-600.00"))

        # Saved one after the other, they make one month: ₹1,000 of sales less ₹600.
        self._import("meesho", sales)
        self._import("meesho", returns)
        channel = self.store.get_period_marketplace_status("122026")["channels"][0]
        self.assertEqual(channel["sales_value"], Decimal("400.00"))

    def test_06_status_words_are_read_whole(self) -> None:
        text = "\n".join(
            [
                "Sub Order No,Order Date,Taxable Value,Order Status,End Customer State,GST Rate",
                "1_1,2026-12-03,400,Scanning,Karnataka,5",
                "2_1,2026-12-03,400,Return Cancelled,Karnataka,5",
                "3_1,2026-12-03,400,RTO Delivered,Karnataka,5",
                "4_1,2026-12-03,400,Cancelled,Karnataka,5",
            ]
        )
        parsed = parse_meesho_sales_csv(text)
        self.assertEqual((parsed.sale_rows, parsed.return_rows, parsed.cancelled_rows_skipped), (2, 1, 1))

    def test_07_tcs_taxable_amount_is_not_the_tcs(self) -> None:
        text = (
            "sub_order_num,order_date,tcs_taxable_amount,gst_rate,end_customer_state_new\n"
            "1_1,2026-12-03,400,5,Karnataka"
        )
        parsed = parse_meesho_sales_csv(text)
        self.assertEqual(parsed.net_taxable_value, Decimal("400.00"))
        self.assertEqual(parsed.tcs_total, Decimal("0.00"))

    def test_08_one_gst_amount_is_split_by_the_brands_own_state(self) -> None:
        text = (
            "Order Id,Invoice Number,Order Date,Invoice Date,Taxable Value,GST Amount,Place of Supply\n"
            "N-1,NYK-1,2026-11-28,2026-12-02,1000,180,Maharashtra"
        )
        parsed = parse_nykaa_sales_csv(text, seller_state="MH")
        self.assertEqual((parsed.net_cgst, parsed.net_sgst, parsed.net_igst),
                         (Decimal("90.00"), Decimal("90.00"), Decimal("0.00")))
        self.assertEqual(parsed.rows[0].invoice_date, date(2026, 12, 2))

    def test_09_a_total_nobody_explains_is_never_silent(self) -> None:
        text = (
            "sub_order_num,order_date,total_taxable_sale_value,tax_amount,total_invoice_value,end_customer_state_new\n"
            "1_1,2026-12-03,400,20,479,Karnataka"
        )
        parsed = parse_meesho_sales_csv(text)
        self.assertEqual(parsed.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("₹59.00", parsed.exceptions[0].narration)

    def test_10_split_and_cancelled_invoices_do_not_stop_the_file(self) -> None:
        text = "\n".join(
            [
                "Sale Order Code,Display Order Code,Invoice Code,Invoice Created,Invoice Status",
                "SO-1,#6001,UNI/1,2026-12-03,COMPLETE",
                "SO-2,#6002,UNI/2,2026-12-03,CANCELLED",
                "SO-2,#6002,UNI/3,2026-12-04,COMPLETE",
                "SO-3,#6003,UNI/4,2026-12-04,COMPLETE",
                "SO-3,#6003,UNI/5,2026-12-05,COMPLETE",
            ]
        )
        parsed = parse_external_invoices_csv(text)
        self.assertEqual({m.order_id: m.invoice_number for m in parsed.mappings},
                         {"#6001": "UNI/1", "#6002": "UNI/3"})
        self.assertEqual([e.code for e in parsed.exceptions], ["ORDER_HAS_TWO_INVOICES"])
        resp = self.client.post(
            "/api/v1/workspace/sales/external-invoices",
            json={"csv_text": text, "filename": "uniware.csv"},
            headers=self.headers,
        )
        self.assertEqual((resp.json().get("result") or resp.json())["mappings_saved"], 2)


if __name__ == "__main__":
    unittest.main()
