"""Sprint A5b tests: Monthly Filing UI wiring, opening credit ledger & official downloads."""

from __future__ import annotations

import json
import re
import tempfile
import unittest
from defusedxml import ElementTree as ET
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.export.gstn_gstr1 import validate_gstn_gstr1_payload
from src.export.gstn_gstr3b import validate_gstn_gstr3b_payload

ROOT = Path(__file__).resolve().parents[1]
BRAND_GSTIN = "27AABCL1234C1Z4"
BUYER_GSTIN_MH = "27AABCP3322K1ZI"


def _real_dec_2026_csvs() -> tuple[str, str, str]:
    shopify_csv = "\n".join(
        [
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,Shipping Name,"
            "Shipping Province,Buyer GSTIN,Subtotal,Taxes,Total,Lineitem price,Lineitem quantity,"
            "Lineitem name,Lineitem sku,HSN,Currency,Notes",
            "#8101,2026-12-02 10:00:00 +0530,paid,fulfilled,Razorpay,Customer,Karnataka,,"
            "120000.00,21600.00,141600.00,120000.00,1,Cotton Tee,TEE-1,610910,INR,",
            "#8102,2026-12-03 10:00:00 +0530,paid,fulfilled,Razorpay,Customer,Maharashtra,,"
            "4000.00,200.00,4200.00,4000.00,1,Cotton Tee,TEE-1,610910,INR,",
            f"#8103,2026-12-04 10:00:00 +0530,paid,fulfilled,Razorpay,Customer,Maharashtra,"
            f"{BUYER_GSTIN_MH},10000.00,500.00,10500.00,10000.00,1,Cotton Tee,TEE-1,610910,INR,",
        ]
    )
    shiprocket_csv = "\n".join(
        [
            "Channel Order ID,AWB Code,Courier Company,Status,Payment Mode,Order Total,"
            "COD Amount,Remitted Amount,Remittance UTR,Remittance Date,Forward Freight,"
            "RTO Freight,Weight Discrepancy,Shipped Date,RTO Delivered Date",
            "#8101,AWB8101,Delhivery,Delivered,Prepaid,141600.00,0.00,0.00,,,"
            "0.00,0.00,0.00,2026-12-02,",
            "#8102,AWB8102,Delhivery,Delivered,Prepaid,4200.00,0.00,0.00,,,"
            "0.00,0.00,0.00,2026-12-03,",
            "#8103,AWB8103,Delhivery,Delivered,Prepaid,10500.00,0.00,0.00,,,"
            "0.00,0.00,0.00,2026-12-04,",
        ]
    )
    razorpay_csv = "\n".join(
        [
            "entity_id,order_receipt,type,amount,fee,tax,credit,debit,settlement_utr,settled_at",
            "pay_8101,#8101,payment,141600.00,0.00,0.00,141600.00,0.00,UTR8101,2026-12-05",
            "pay_8102,#8102,payment,4200.00,0.00,0.00,4200.00,0.00,UTR8102,2026-12-06",
            "pay_8103,#8103,payment,10500.00,0.00,0.00,10500.00,0.00,UTR8103,2026-12-07",
        ]
    )
    return shopify_csv, shiprocket_csv, razorpay_csv


class TestA5bMonthlyFilingUI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "lemon_a5b_test.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token_resp = self.client.get("/api/v1/security/csrf")
        self.assertEqual(token_resp.status_code, 200)
        self.headers = {"X-Lemon-CSRF": token_resp.json()["csrf_token"]}

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._tmp.cleanup()

    def test_real_non_sample_company_shopify_sales_and_foreign_saas_rcm_e2e(self) -> None:
        r_profile = self.client.post(
            "/api/v1/workspace/profile",
            headers=self.headers,
            json={
                "brand_name": "Kora Botanics Pvt Ltd",
                "brand_state": "MH",
                "brand_gstin": BRAND_GSTIN,
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
        )
        self.assertEqual(r_profile.status_code, 200, r_profile.text)

        r_ws0 = self.client.get("/api/v1/workspace/state")
        self.assertEqual(r_ws0.status_code, 200)
        self.assertIs(r_ws0.json()["seeded"], False)

        shopify_csv, shiprocket_csv, razorpay_csv = _real_dec_2026_csvs()
        r_sales = self.client.post(
            "/api/v1/workspace/sales/save",
            headers=self.headers,
            json={
                "seller_state": "MH",
                "shopify_csv": shopify_csv,
                "shiprocket_csv": shiprocket_csv,
                "razorpay_csv": razorpay_csv,
                "recon_date": "2026-12-15",
                "company_id": "default",
                "return_period": "122026",
            },
        )
        self.assertIn(r_sales.status_code, (200, 422), r_sales.text)

        r_bill = self.client.post(
            "/api/v1/workspace/bills/save",
            headers=self.headers,
            json={
                "draft": {
                    "bill_id": "REAL-SAAS-SHOPIFY",
                    "vendor_name": "Shopify Inc.",
                    "invoice_no": "SHP-USD-122026",
                    "invoice_date": "2026-12-10",
                    "currency": "USD",
                    "usd_amount": "39.00",
                    "fx_rate": "85.00",
                    "taxable_value": "3315.00",
                    "total_amount": "3315.00",
                    "confidence": "0.98",
                    "founder_approved": True,
                },
                "booking_date": "2026-12-14",
                "return_period": "122026",
                "company_id": "default",
            },
        )
        self.assertEqual(r_bill.status_code, 200, r_bill.text)

        r_ws = self.client.get("/api/v1/workspace/state")
        self.assertEqual(r_ws.status_code, 200)
        ws_body = r_ws.json()
        self.assertIs(ws_body["seeded"], False)
        self.assertEqual(ws_body["total_bills"], 1)
        self.assertEqual(ws_body["verified_rcm_igst_payable"], "596.70")
        self.assertEqual(ws_body["latest_sales_recon"]["return_period"], "122026")

        r_put = self.client.put(
            "/api/v1/filing/credit-ledger/122026",
            headers=self.headers,
            json={
                "company_id": "default",
                "opening_itc_igst": "1000.00",
                "opening_itc_cgst": "200.00",
                "opening_itc_sgst": "200.00",
            },
        )
        self.assertEqual(r_put.status_code, 200, r_put.text)
        r_get = self.client.get(
            "/api/v1/filing/credit-ledger/122026", params={"company_id": "default"}
        )
        self.assertEqual(r_get.status_code, 200, r_get.text)
        ledger_body = r_get.json()
        self.assertEqual(ledger_body["opening_itc_igst"], "1000.00")
        self.assertEqual(ledger_body["opening_itc_cgst"], "200.00")
        self.assertEqual(ledger_body["opening_itc_sgst"], "200.00")

        # Exact frontend payload shape: no outward_lines, no rcm_taxable_value, no ims_records.
        r_prep = self.client.post(
            "/api/v1/filing/prepare/122026",
            headers=self.headers,
            json={
                "company_id": "default",
                "as_of_date": "2027-01-10",
                "auth_mode": "dsc_class3",
            },
        )
        self.assertEqual(r_prep.status_code, 422, r_prep.text)
        body = r_prep.json()
        self.assertEqual(body["status"], "review_draft")
        self.assertEqual(body["safe_end_state"], "needs_review")
        self.assertNotIn("Verified Cleanly", body["plain_english_summary"])
        self.assertIn(
            "TAX_RATE_MISMATCH", {ex["code"] for ex in body["exceptions"]}
        )
        self.assertIs(body["has_sales_data"], True)
        self.assertEqual(body["outward_lines_count"], 3)

        gstr1 = body["gstr1_payload"]
        b2cl = gstr1["b2cl"]
        self.assertEqual(len(b2cl), 1)
        self.assertEqual(b2cl[0]["pos"], "29")
        b2cl_inv = b2cl[0]["inv"][0]
        b2cl_item = b2cl_inv["itms"][0]["itm_det"]
        self.assertEqual(b2cl_inv["val"], "141600.00")
        self.assertEqual(b2cl_item["txval"], "120000.00")
        self.assertEqual(b2cl_item["iamt"], "21600.00")

        b2cs_rows = [
            r
            for r in gstr1["b2cs"]
            if r.get("pos") == "27" and r.get("sply_ty") == "INTRA"
        ]
        self.assertEqual(len(b2cs_rows), 1)
        self.assertEqual(b2cs_rows[0]["txval"], "4000.00")
        self.assertEqual(b2cs_rows[0]["camt"], "100.00")
        self.assertEqual(b2cs_rows[0]["samt"], "100.00")

        b2b_groups = [g for g in gstr1["b2b"] if g.get("ctin") == BUYER_GSTIN_MH]
        self.assertEqual(len(b2b_groups), 1)
        b2b_inv = b2b_groups[0]["inv"][0]
        b2b_item = b2b_inv["itms"][0]["itm_det"]
        self.assertEqual(b2b_item["txval"], "10000.00")
        self.assertEqual(b2b_item["camt"], "250.00")
        self.assertEqual(b2b_item["samt"], "250.00")

        gstr3b = body["gstr3b_payload"]
        osup = gstr3b["sup_details"]["osup_det"]
        self.assertEqual(osup["txval"], "134000.00")
        self.assertEqual(osup["iamt"], "21600.00")
        self.assertEqual(osup["camt"], "350.00")
        self.assertEqual(osup["samt"], "350.00")

        unreg_rows = gstr3b["inter_sup"]["unreg_details"]
        self.assertEqual(len(unreg_rows), 1)
        self.assertEqual(unreg_rows[0]["pos"], "29")
        self.assertEqual(unreg_rows[0]["txval"], "120000.00")
        self.assertEqual(unreg_rows[0]["iamt"], "21600.00")

        self.assertEqual(body["rcm_taxable_value"], "3315.00")
        self.assertEqual(body["rcm_igst"], "596.70")
        isup_rev = gstr3b["sup_details"]["isup_rev"]
        self.assertEqual(isup_rev["txval"], "3315.00")
        self.assertEqual(isup_rev["iamt"], "596.70")

        itc_avl = {row["ty"]: row for row in gstr3b["itc_elg"]["itc_avl"]}
        self.assertEqual(itc_avl["IMPS"]["iamt"], "596.70")
        self.assertEqual(itc_avl["ISRC"]["iamt"], "0.00")
        self.assertEqual(
            body["opening_credit_ledger"],
            {"igst": "1000.00", "cgst": "200.00", "sgst": "200.00"},
        )
        util = body["result"]["gstr3b_utilization"]
        self.assertEqual(util["itc_igst_available"], "1596.70")
        self.assertEqual(util["cash_payable_rcm_igst"], "596.70")
        # Rule 88A exhausts IGST credit then applies surplus CGST/SGST ITC to IGST,
        # so total cash payable stays exact while per-head cash shifts across heads.
        self.assertEqual(util["cash_payable_igst"], "19603.30")
        self.assertEqual(util["cash_payable_cgst"], "350.00")
        self.assertEqual(util["cash_payable_sgst"], "350.00")
        self.assertEqual(util["total_cash_payable"], "20900.00")

        g1_text = body["gstr1_offline_json_text"]
        g3b_text = body["gstr3b_offline_json_text"]
        parsed_g1 = json.loads(g1_text, parse_float=Decimal)
        parsed_g3b = json.loads(g3b_text, parse_float=Decimal)
        self.assertEqual(validate_gstn_gstr1_payload(parsed_g1), [])
        self.assertEqual(validate_gstn_gstr3b_payload(parsed_g3b), [])
        self.assertIn('"txval": 120000.00', g1_text)
        self.assertIn('"txval": 3315.00', g3b_text)
        self.assertIn('"iamt": 596.70', g3b_text)

        ca_payload = {
            "export_format": "tally_xml",
            "use_workspace_books": True,
            "company_id": "default",
            "company_name": "Kora Botanics Pvt Ltd",
            "brand_state": "MH",
            "brand_gstin": BRAND_GSTIN,
            "return_period": "122026",
        }
        r_tally1 = self.client.post(
            "/api/v1/export/ca-pack", headers=self.headers, json=ca_payload
        )
        self.assertEqual(r_tally1.status_code, 200, r_tally1.text)
        xml_a = r_tally1.json()["content"]
        r_tally2 = self.client.post(
            "/api/v1/export/ca-pack", headers=self.headers, json=ca_payload
        )
        self.assertEqual(r_tally2.status_code, 200, r_tally2.text)
        xml_b = r_tally2.json()["content"]
        self.assertEqual(xml_a, xml_b)
        root = ET.fromstring(xml_a)
        request_data = root.find(".//REQUESTDATA")
        self.assertIsNotNone(request_data)
        nodes = list(request_data) if request_data is not None else []
        ledger_idx = [i for i, n in enumerate(nodes) if n.find("LEDGER") is not None]
        voucher_idx = [i for i, n in enumerate(nodes) if n.find("VOUCHER") is not None]
        self.assertTrue(ledger_idx)
        self.assertTrue(voucher_idx)
        self.assertLess(max(ledger_idx), min(voucher_idx))
        self.assertIn("<GUID>lemon-default-", xml_a)
        vouchers = root.findall(".//VOUCHER")
        self.assertTrue(vouchers)
        for voucher in vouchers:
            amounts = [
                Decimal((node.text or "0").strip())
                for node in voucher.findall(".//ALLLEDGERENTRIES.LIST/AMOUNT")
            ]
            self.assertTrue(amounts)
            self.assertEqual(sum(amounts, Decimal("0.00")), Decimal("0.00"))

        # Persist opening balances directly through prepare with persist_opening_itc=True.
        r_prep_update = self.client.post(
            "/api/v1/filing/prepare/122026",
            headers=self.headers,
            json={
                "company_id": "default",
                "as_of_date": "2027-01-10",
                "auth_mode": "dsc_class3",
                "opening_itc_igst": "1500.00",
                "opening_itc_cgst": "300.00",
                "opening_itc_sgst": "300.00",
                "persist_opening_itc": True,
            },
        )
        self.assertEqual(r_prep_update.status_code, 422, r_prep_update.text)
        self.assertEqual(
            r_prep_update.json()["opening_credit_ledger"],
            {"igst": "1500.00", "cgst": "300.00", "sgst": "300.00"},
        )
        r_get_after = self.client.get(
            "/api/v1/filing/credit-ledger/122026", params={"company_id": "default"}
        )
        self.assertEqual(r_get_after.status_code, 200)
        updated_ledger = r_get_after.json()
        self.assertEqual(updated_ledger["opening_itc_igst"], "1500.00")
        self.assertEqual(updated_ledger["opening_itc_cgst"], "300.00")
        self.assertEqual(updated_ledger["opening_itc_sgst"], "300.00")

    def test_frontend_monthly_filing_wiring_and_rebuilt_static_bundle(self) -> None:
        tab_path = ROOT / "frontend" / "src" / "pages" / "MonthlyFilingTab.tsx"
        api_path = ROOT / "frontend" / "src" / "lib" / "api.ts"
        tab_source = tab_path.read_text(encoding="utf-8")
        api_source = api_path.read_text(encoding="utf-8")

        self.assertIn("/api/v1/filing/prepare/", api_source)
        self.assertIn("/api/v1/filing/credit-ledger/", api_source)
        self.assertIn("apiPostRaw", api_source)
        self.assertIn("apiPut", api_source)
        self.assertIn("prepareMonthlyFiling", tab_source)
        self.assertIn("getOpeningCreditLedger", tab_source)
        self.assertIn("saveOpeningCreditLedger", tab_source)
        # One saved choice per bill; the screen never sends its own list of bills.
        self.assertIn("saveCreditChoice", tab_source)
        self.assertNotIn("ims_records", tab_source)

        anti_patterns = [
            "outward_lines: []",
            "outward_lines: isSampleMode",
            "rcm_taxable_value: isSampleMode",
            "rcm_taxable_value: '0.00'",
            'rcm_taxable_value: "0.00"',
        ]
        for pattern in anti_patterns:
            self.assertNotIn(pattern, tab_source)
        self.assertIsNone(re.search(r"\bF0[1-9]\b|\bF1[0-3]\b", tab_source))
        self.assertIsNone(re.search(r"<div[\s>]", tab_source, flags=re.IGNORECASE))
        self.assertIsNone(re.search(r"<span[\s>]", tab_source, flags=re.IGNORECASE))
        self.assertNotIn("className=", tab_source)
        self.assertNotIn("style={{", tab_source)
        self.assertNotIn("JSON.stringify(", tab_source)

        self.assertIn("GSTR-1 Offline JSON", tab_source)
        self.assertIn("GSTR-3B Offline JSON", tab_source)
        self.assertIn("Tally Prime XML", tab_source)
        self.assertIn("gstr1_offline_json_text", tab_source)
        self.assertIn("gstr3b_offline_json_text", tab_source)
        self.assertIn("lemon_gstr1_offline_", tab_source)
        self.assertIn("lemon_gstr3b_offline_", tab_source)
        self.assertNotIn("GSTR-3B Summary", tab_source)
        self.assertNotIn("downloadCAPack('gstr3b_json')", tab_source)

        static_dir = ROOT / "src" / "api" / "static"
        index_html = (static_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn('id="root"', index_html)
        js_files = list((static_dir / "assets").glob("*.js"))
        self.assertTrue(js_files)
        bundle_text = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in js_files)
        self.assertIn("/api/v1/filing/prepare/", bundle_text)
        self.assertIn("/api/v1/filing/credit-ledger/", bundle_text)

        r_home = self.client.get("/")
        self.assertEqual(r_home.status_code, 200)
        self.assertIn('id="root"', r_home.text)
        assets = re.findall(r'(?:src|href)="(/static/assets/[^"]+)"', r_home.text)
        self.assertGreaterEqual(len(assets), 2)
        for asset_path in assets:
            self.assertEqual(self.client.get(asset_path).status_code, 200)


if __name__ == "__main__":
    unittest.main()
