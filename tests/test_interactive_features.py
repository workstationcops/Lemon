"""Comprehensive tests for the Track B interactive upgrade features.

Covers:
1. GSTR-2B "Are these the same invoice?" near-match persistence, To-Do card, dismiss,
   and 1-click confirm (updates invoice_no, re-reconciles GSTR-2B, unlocks ITC).
2. Shopify "Save this tax code?" AI card (`hsn_suggestions` from `/api/v1/shopify/audit`
   -> `/api/v1/hsn/overrides` persistence) + frontend UI wiring.
3. TDS Tab endpoints (`/api/v1/tds/overview`, `/api/v1/tds/pre-pay-check`, and 1-click
   Challan 281 / Form 140 / Form 144 / Form 26Q CSV downloads) including threshold
   approaching/crossing warnings, catch-up TDS, Sec 206AA missing PAN, 194I monthly limit,
   and Sole Prop <= 1 Cr exemption.
4. Interactive 5-Step Monthly Close Bar + Visual Cash Dashboard (`/api/v1/workspace/monthly-dashboard`)
   across multiple months, exact Decimal math, and step transitions.
5. Actionable Ask Lemon (`/api/v1/founder/assist`): preview-only (zero DB mutations until confirm)
   for clean bill approval, GST invoice creation, and WhatsApp supplier reminders.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.ai.decisions import DecisionsResult
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.schemas import GSTR2BNearMatchSuggestion, default_today_ist

ROOT = Path(__file__).resolve().parents[1]
BRAND_GSTIN = "27AABCL1234C1Z4"
VENDOR_GSTIN = "27AABCP3322K1ZI"
PROFILE_PAYLOAD = {
    "brand_name": "Lemon Interactive Apparel Pvt Ltd",
    "brand_gstin": BRAND_GSTIN,
    "brand_state": "MH",
    "entity_type": "private_limited",
    "prior_fy_turnover_inr": "25000000.00",
}


def _client_in(tmp: str) -> tuple[WorkspaceStore, TestClient]:
    store = WorkspaceStore(Path(tmp) / "interactive.db")
    set_workspace_store(store)
    client = TestClient(app)
    r = client.post("/api/v1/workspace/profile", json=PROFILE_PAYLOAD)
    if r.status_code != 200:
        raise RuntimeError(r.text)
    return store, client


def _gstr2b_doc_json(
    *,
    return_period: str = "122026",
    supplier_gstin: str = VENDOR_GSTIN,
    supplier_name: str = "Apex Packaging Pvt Ltd",
    invoice_no: str = "APX/26-27/099",
    dt_str: str = "10-12-2026",
    txval: float = 10000.0,
    camt: float = 900.0,
    samt: float = 900.0,
) -> str:
    payload = {
        "data": {
            "rtnprd": return_period,
            "gstin": BRAND_GSTIN,
            "docdata": {
                "b2b": [
                    {
                        "ctin": supplier_gstin,
                        "trdnm": supplier_name,
                        "inv": [
                            {
                                "inum": invoice_no,
                                "dt": dt_str,
                                "val": round(txval + camt + samt, 2),
                                "pos": "27",
                                "itcavl": "Y",
                                "items": [
                                    {
                                        "num": 1,
                                        "rt": 18,
                                        "txval": txval,
                                        "igst": 0.0,
                                        "cgst": camt,
                                        "sgst": samt,
                                        "cess": 0.0,
                                    }
                                ],
                            }
                        ],
                    }
                ]
            },
        }
    }
    return json.dumps(payload)


def _save_bill(
    client: TestClient,
    *,
    bill_id: str,
    vendor_name: str,
    vendor_gstin: str,
    invoice_no: str,
    invoice_date: str,
    received_on: str = "",
    taxable: str = "10000.00",
    cgst: str = "900.00",
    sgst: str = "900.00",
    igst: str = "0.00",
    founder_approved: bool = True,
    confidence: str = "",
    category: str = "packaging_goods",
) -> None:
    tot = str(
        Decimal(taxable) + Decimal(cgst) + Decimal(sgst) + Decimal(igst)
    )
    eff_conf = confidence or ("0.96" if founder_approved else "0.84")
    draft: dict[str, object] = {
        "bill_id": bill_id,
        "source": "pdf_digital",
        "filename": f"{bill_id}.pdf",
        "vendor_name": vendor_name,
        "vendor_gstin": vendor_gstin,
        "vendor_state": "MH",
        "place_of_supply": "MH",
        "invoice_no": invoice_no,
        "invoice_date": invoice_date,
        "hsn_or_sac": "481910",
        "description": "Corrugated mailer boxes",
        "category": category,
        "currency": "INR",
        "taxable_value": taxable,
        "cgst": cgst,
        "sgst": sgst,
        "igst": igst,
        "total_amount": tot,
        "buyer_gstin_on_bill": True,
        "confidence": eff_conf,
        "founder_approved": founder_approved,
    }
    if received_on:
        draft["received_on"] = received_on
    resp = client.post("/api/v1/workspace/bills/save", json={"draft": draft})
    if resp.status_code not in (200, 422):
        raise RuntimeError(resp.text)


class TestGSTR2BNearMatchAI(unittest.TestCase):
    def test_near_match_save_inbox_dismiss_and_confirm_unlocks_itc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, client = _client_in(tmp)
            try:
                # Typo mismatch vs GSTR-2B ('APX-2627-99' in books vs 'APX/26-27/099' in portal;
                # wait: _norm_relaxed_inv preserves distinct tokens if different like 'INV-042' vs 'INV-058')
                books_inv = "APX-042"
                portal_inv = "APX-058"
                _save_bill(
                    client,
                    bill_id="NM-BILL-1",
                    vendor_name="Apex Packaging Pvt Ltd",
                    vendor_gstin=VENDOR_GSTIN,
                    invoice_no=books_inv,
                    invoice_date="2026-12-10",
                    founder_approved=True,
                )

                suggestion = GSTR2BNearMatchSuggestion(
                    supplier_gstin=VENDOR_GSTIN,
                    supplier_name="Apex Packaging Pvt Ltd",
                    books_invoice_no=books_inv,
                    gstr2b_invoice_no=portal_inv,
                    books_invoice_date=date(2026, 12, 10),
                    gstr2b_invoice_date=date(2026, 12, 10),
                    date_diff_days=0,
                    books_taxable=Decimal("10000.00"),
                    gstr2b_taxable=Decimal("10000.00"),
                    books_tax=Decimal("1800.00"),
                    gstr2b_tax=Decimal("1800.00"),
                    taxable_diff=Decimal("0.00"),
                    total_diff=Decimal("0.00"),
                    tax_diff=Decimal("0.00"),
                    probability=Decimal("0.94"),
                    reason="Same supplier GSTIN, date, and amount; invoice digits differ by likely typo.",
                )

                g2b_json = _gstr2b_doc_json(invoice_no=portal_inv)

                def fake_attach(recon):
                    return recon.model_copy(update={"near_match_suggestions": (suggestion,)})

                with patch(
                    "src.api.routers.workspace.attach_gstr2b_near_match_suggestions",
                    side_effect=fake_attach,
                ):
                    r_save = client.post(
                        "/api/v1/workspace/gstr2b/save",
                        json={"gstr2b_json": g2b_json},
                    )
                self.assertIn(r_save.status_code, (200, 422), r_save.text)
                save_body = r_save.json()
                g2b_snap = save_body["workspace"]["latest_gstr2b_recon"]
                self.assertEqual(len(g2b_snap["near_match_suggestions"]), 1)
                self.assertEqual(g2b_snap["safe_claimable_itc_table_4a5"], "0.00")

                # Verify To-Do inbox exposes the 1-click "Are these the same invoice?" card
                inbox = client.get("/api/v1/founder/inbox").json()
                nm_items = [
                    it
                    for it in inbox["items"]
                    if it["action_kind"] == "confirm_gstr2b_near_match"
                ]
                self.assertEqual(len(nm_items), 1)
                self.assertEqual(nm_items[0]["title"], "Are these the same invoice?")
                self.assertEqual(nm_items[0]["action_label"], "Yes, same invoice")

                # Verify dismissing hides it permanently (and keeps invoice_no unchanged)
                r_dismiss = client.post(
                    "/api/v1/workspace/gstr2b/near-match/confirm",
                    json={
                        "supplier_gstin": VENDOR_GSTIN,
                        "books_invoice_no": books_inv,
                        "gstr2b_invoice_no": portal_inv,
                        "decision": "dismiss",
                        "return_period": "122026",
                    },
                )
                self.assertEqual(r_dismiss.status_code, 200, r_dismiss.text)
                self.assertEqual(
                    len(r_dismiss.json()["workspace"]["latest_gstr2b_recon"]["near_match_suggestions"]),
                    0,
                )

                # Re-attach suggestion on fresh run and test 1-click CONFIRM
                with patch(
                    "src.api.routers.workspace.attach_gstr2b_near_match_suggestions",
                    side_effect=fake_attach,
                ):
                    client.post(
                        "/api/v1/workspace/gstr2b/save",
                        json={"gstr2b_json": g2b_json},
                    )
                r_confirm = client.post(
                    "/api/v1/workspace/gstr2b/near-match/confirm",
                    json={
                        "supplier_gstin": VENDOR_GSTIN,
                        "books_invoice_no": books_inv,
                        "gstr2b_invoice_no": portal_inv,
                        "decision": "confirm",
                        "return_period": "122026",
                    },
                )
                self.assertEqual(r_confirm.status_code, 200, r_confirm.text)
                c_body = r_confirm.json()
                self.assertEqual(c_body["status"], "confirmed")
                self.assertEqual(c_body["new_invoice_no"], portal_inv)
                self.assertEqual(c_body["safe_claimable_itc_table_4a5"], "1800.00")
                self.assertEqual(c_body["at_risk_itc_missing_or_mismatch"], "0.00")
                g2b_after = c_body["workspace"]["latest_gstr2b_recon"]
                self.assertEqual(g2b_after["near_match_suggestions"], [])
                self.assertEqual(g2b_after["safe_claimable_itc_table_4a5"], "1800.00")

                # Audit history preserved on the bill
                hist = client.get("/api/v1/workspace/bills/NM-BILL-1/history").json()
                self.assertTrue(
                    any(ev["action"] == "gstr2b_near_match_confirmed" for ev in hist["events"])
                )
            finally:
                set_workspace_store(None)


class TestShopifyHSNSuggestionCard(unittest.TestCase):
    def test_shopify_hsn_suggestion_and_one_click_save_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _store, client = _client_in(tmp)
            try:
                catalog = json.dumps(
                    {
                        "schema_version": "1.0",
                        "shop_domain": "lemon-interactive.myshopify.com",
                        "api_version": "2026-07",
                        "tax_mode": "managed_mode",
                        "products": {
                            "edges": [
                                {
                                    "node": {
                                        "id": "gid://shopify/Product/101",
                                        "title": "Everyday Organic Cotton Tee",
                                        "productType": "Apparel",
                                        "tags": ["cotton", "basics"],
                                        "collections": {"edges": []},
                                        "metafields": {"edges": []},
                                        "variants": {
                                            "edges": [
                                                {
                                                    "node": {
                                                        "id": "gid://shopify/ProductVariant/201",
                                                        "sku": "LMN-TEE-99",
                                                        "price": "999.00",
                                                        "planned_discount_pct": "0.00",
                                                        "monthly_units": 50,
                                                        "inventoryItem": {
                                                            "id": "gid://shopify/InventoryItem/301",
                                                            "harmonizedSystemCode": "",
                                                        },
                                                    }
                                                }
                                            ]
                                        },
                                    }
                                }
                            ]
                        },
                    }
                )
                def fake_call_decisions(**kwargs):
                    qs = kwargs["questions"]
                    keys = list(qs["sku_1"]["criteria"].keys())
                    probs = {
                        k: ("0.95" if k == "610910" else "0.00")
                        for k in keys
                    }
                    other = [k for k in keys if k != "610910"]
                    if other:
                        probs[other[0]] = "0.05"
                    return DecisionsResult(
                        answers={
                            "sku_1": {
                                "type": "choice",
                                "probabilities": probs,
                                "choice": "610910",
                                "confidence": "0.95",
                            }
                        },
                        usage={"prompt_tokens": 120, "candidates_tokens": 24},
                        model_name="gemini-3-flash-preview",
                        input_tokens=120,
                        raw_usd_cost=Decimal("0.0001"),
                        inr_cost=Decimal("0.01"),
                        cache_hit=False,
                    )

                with (
                    patch("src.ai.hsn_decisions.DecisionsClient.is_enabled", return_value=True),
                    patch("src.ai.hsn_decisions.DecisionsClient.call_decisions", side_effect=fake_call_decisions),
                ):
                    r_audit = client.post(
                        "/api/v1/shopify/audit",
                        json={
                            "shop_domain": "lemon-interactive.myshopify.com",
                            "catalog_json": catalog,
                            "seller_state": "MH",
                            "buyer_state": "KA",
                        },
                    )
                self.assertIn(r_audit.status_code, (200, 422), r_audit.text)
                suggestions = r_audit.json()["result"].get("hsn_suggestions", [])
                self.assertEqual(len(suggestions), 1)
                self.assertEqual(suggestions[0]["sku"], "LMN-TEE-99")
                self.assertEqual(suggestions[0]["suggested_hsn"], "610910")
                self.assertTrue(suggestions[0]["can_confirm_override"])

                # Simulate clicking "Save this tax code?"
                r_save = client.post(
                    "/api/v1/hsn/overrides",
                    json={
                        "sku": "LMN-TEE-99",
                        "hsn_code": suggestions[0]["suggested_hsn"],
                        "description": suggestions[0]["hsn_description"],
                        "notes": "Confirmed from Shopify tax code suggestion",
                    },
                )
                self.assertEqual(r_save.status_code, 200, r_save.text)
                r_list = client.get("/api/v1/hsn/overrides")
                self.assertEqual(r_list.json()["count"], 1)
                self.assertEqual(r_list.json()["overrides"][0]["hsn_code"], "610910")
            finally:
                set_workspace_store(None)


class TestTDSTabOverviewAndWarnings(unittest.TestCase):
    def test_vendor_totals_approaching_crossing_prepay_warning_and_exports(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _store, client = _client_in(tmp)
            try:
                # 1. Record ₹78,000 across 3 clean Sec 194C contractor bills (< ₹30k single & < ₹1L FY)
                for idx, inv_dt in enumerate(("2026-05-05", "2026-07-12", "2026-10-14"), start=1):
                    r_rec = client.post(
                        "/api/v1/tds/register/entries",
                        json={
                            "section": "194C",
                            "vendor_name": "Meta India Ad Studio",
                            "vendor_pan": "AABCM1234A",
                            "deductee_type": "company",
                            "invoice_no": f"META-0{idx}",
                            "invoice_date": inv_dt,
                            "invoice_taxable_inr": "26000.00",
                        },
                    )
                    self.assertEqual(r_rec.status_code, 200, r_rec.text)

                r_ov = client.get("/api/v1/tds/overview?financial_year=2026-27")
                self.assertEqual(r_ov.status_code, 200, r_ov.text)
                ov = r_ov.json()
                self.assertEqual(ov["financial_year"], "2026-27")
                self.assertEqual(ov["vendors_approaching_count"], 1)
                self.assertEqual(len(ov["vendor_rows"]), 1)
                row = ov["vendor_rows"][0]
                self.assertEqual(row["cumulative_taxable_inr"], "78000.00")
                self.assertEqual(row["headroom_inr"], "22000.00")
                self.assertEqual(row["warning_level"], "approaching")

                # 2. Pre-pay warning check: adding ₹25,000 pushes vendor to ₹1,03,000 -> crosses ₹1L + catchup!
                r_pre = client.post(
                    "/api/v1/tds/pre-pay-check",
                    json={
                        "section": "194C",
                        "vendor_name": "Meta India Ad Studio",
                        "vendor_pan": "AABCM1234A",
                        "deductee_type": "company",
                        "invoice_date": "2026-12-10",
                        "invoice_taxable_inr": "25000.00",
                    },
                )
                self.assertEqual(r_pre.status_code, 200, r_pre.text)
                pre = r_pre.json()
                self.assertTrue(pre["crosses_threshold_now"])
                self.assertEqual(pre["warning_level"], "crossed")
                self.assertEqual(pre["prior_fy_spend_inr"], "78000.00")
                self.assertEqual(pre["new_fy_spend_inr"], "103000.00")
                # 2% of 25,000 (500) + 2% catchup on 78,000 (1,560) = 2,060.00
                self.assertEqual(pre["calculation"]["total_tds_payable"], "2060.00")

                # 2b. Pre-pay quick check typing ONLY vendor name (no PAN) still matches saved PAN vendor
                r_pre_nopan = client.post(
                    "/api/v1/tds/pre-pay-check",
                    json={
                        "section": "194C",
                        "vendor_name": "meta india ad studio",
                        "deductee_type": "company",
                        "invoice_date": "2026-12-10",
                        "invoice_taxable_inr": "25000.00",
                    },
                )
                self.assertEqual(r_pre_nopan.status_code, 200, r_pre_nopan.text)
                pre_nopan = r_pre_nopan.json()
                self.assertTrue(pre_nopan["crosses_threshold_now"])
                self.assertEqual(pre_nopan["prior_fy_spend_inr"], "78000.00")
                self.assertEqual(pre_nopan["calculation"]["total_tds_payable"], "2060.00")

                # 3. Pre-pay warning for vendor approaching (e.g. Rs 18k -> 96k/100k = 96%)
                r_near = client.post(
                    "/api/v1/tds/pre-pay-check",
                    json={
                        "section": "194C",
                        "vendor_name": "Meta India Ad Studio",
                        "vendor_pan": "AABCM1234A",
                        "deductee_type": "company",
                        "invoice_date": "2026-12-10",
                        "invoice_taxable_inr": "18000.00",
                    },
                )
                self.assertEqual(r_near.status_code, 200)
                near = r_near.json()
                self.assertTrue(near["approaching_threshold"])
                self.assertEqual(near["warning_level"], "approaching")
                self.assertEqual(near["headroom_after_inr"], "4000.00")

                # 4. Record the crossing bill + a foreign SaaS Sec 195 bill & verify all 4 1-click CSV exports
                client.post(
                    "/api/v1/tds/register/entries",
                    json={
                        "section": "194C",
                        "vendor_name": "Meta India Ad Studio",
                        "vendor_pan": "AABCM1234A",
                        "deductee_type": "company",
                        "invoice_no": "META-04",
                        "invoice_date": "2026-12-10",
                        "invoice_taxable_inr": "25000.00",
                    },
                )
                client.post(
                    "/api/v1/tds/register/entries",
                    json={
                        "section": "195",
                        "vendor_name": "Shopify International",
                        "vendor_pan_available": False,
                        "deductee_type": "foreign_non_resident",
                        "invoice_no": "SHP-INT-1",
                        "invoice_date": "2026-12-11",
                        "usd_amount": "100.00",
                        "sec_195_treaty_rate": "0.10",
                    },
                )
                for path in (
                    "/api/v1/tds/export/challan-281?financial_year=2026-27",
                    "/api/v1/tds/export/form-140?financial_year=2026-27",
                    "/api/v1/tds/export/form-144?financial_year=2026-27",
                    "/api/v1/tds/export/form-26q?financial_year=2026-27",
                ):
                    dl = client.get(path)
                    self.assertEqual(dl.status_code, 200, path)
                    self.assertIn("text/csv", dl.headers.get("content-type", ""))
                    self.assertGreater(len(dl.text.splitlines()), 1)
            finally:
                set_workspace_store(None)


class TestMonthlyCloseAndCashDashboard(unittest.TestCase):
    def test_five_step_close_bar_and_multi_month_cash_series(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _store, client = _client_in(tmp)
            try:
                # Pending bill in 122026 + clean sales & GSTR-2B across 112026 and 122026
                _save_bill(
                    client,
                    bill_id="DASH-B1",
                    vendor_name="Apex Packaging Pvt Ltd",
                    vendor_gstin=VENDOR_GSTIN,
                    invoice_no="APX/2627/111",
                    invoice_date="2026-12-08",
                    founder_approved=False,
                )
                _save_bill(
                    client,
                    bill_id="DASH-B0",
                    vendor_name="Apex Packaging Pvt Ltd",
                    vendor_gstin=VENDOR_GSTIN,
                    invoice_no="APX/2627/050",
                    invoice_date="2026-11-12",
                    founder_approved=True,
                )
                shopify_csv = "\n".join(
                    [
                        "Name,Created at,Financial Status,Fulfillment Status,Payment Method,Shipping Name,Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Currency,Lineitem quantity,Lineitem name,Lineitem price,Lineitem sku,Notes",
                        "ORD-NOV,2026-11-15 10:00:00 +0530,paid,fulfilled,Razorpay,Meera Roy,Maharashtra,1000.00,0.00,0.00,50.00,1050.00,INR,1,Cotton Tee,1050.00,TEE-1,",
                        "ORD-DEC,2026-12-12 10:00:00 +0530,pending,fulfilled,Cash on Delivery (COD),Diya Nair,Maharashtra,2000.00,0.00,0.00,100.00,2100.00,INR,2,Cotton Tee,1050.00,TEE-1,",
                    ]
                )
                shiprocket_csv = "\n".join(
                    [
                        "Channel Order ID,AWB Code,Courier Company,Status,Payment Mode,Order Total,COD Amount,Remitted Amount,Remittance UTR,Remittance Date,Forward Freight,RTO Freight,Weight Discrepancy,Shipped Date,RTO Delivered Date",
                        "ORD-NOV,AWB-N1,Delhivery,Delivered,Prepaid,1050.00,0.00,0.00,,,60.00,0.00,0.00,2026-11-15,",
                        "ORD-DEC,AWB-D1,Bluedart,Delivered,COD,2100.00,2100.00,0.00,,,75.00,0.00,0.00,2026-12-12,",
                    ]
                )
                razorpay_csv = "\n".join(
                    [
                        "entity_id,order_receipt,type,amount,fee,tax,credit,settlement_utr,settled_at",
                        "pay_NOV1,ORD-NOV,payment,1050.00,21.00,3.78,1025.22,RZP20261118001,2026-11-18",
                    ]
                )
                r_sales = client.post(
                    "/api/v1/workspace/sales/save",
                    json={
                        "seller_state": "MH",
                        "shopify_csv": shopify_csv,
                        "shiprocket_csv": shiprocket_csv,
                        "razorpay_csv": razorpay_csv,
                    },
                )
                self.assertIn(r_sales.status_code, (200, 422), r_sales.text)

                g2b_dec = _gstr2b_doc_json(
                    return_period="122026",
                    invoice_no="APX/2627/111",
                    dt_str="08-12-2026",
                )
                client.post("/api/v1/workspace/gstr2b/save", json={"gstr2b_json": g2b_dec})

                r_dash = client.get("/api/v1/workspace/monthly-dashboard?return_period=122026")
                self.assertEqual(r_dash.status_code, 200, r_dash.text)
                dash = r_dash.json()
                self.assertEqual(dash["active_return_period"], "122026")
                periods = [pt["return_period"] for pt in dash["monthly_series"]]
                self.assertEqual(periods, ["112026", "122026"])
                close_bar = dash["close_bar"]
                self.assertEqual(len(close_bar["steps"]), 5)
                self.assertEqual(
                    [s["label"] for s in close_bar["steps"]],
                    ["Bills", "Sales", "Bank", "Supplier credit", "Ready for CA"],
                )
                # Step 1 (Bills) should not be 'done' while DASH-B1 is pending, Bank is pending
                self.assertNotEqual(close_bar["steps"][0]["status"], "done")
                self.assertEqual(close_bar["steps"][2]["action_target"], "setup_banking")
                self.assertEqual(close_bar["steps"][3]["action_target"], "filing_step2")

                # Current metrics have exact Decimal strings for Cash Received, Stuck COD, Cash GST Due, Credit Left
                cur = dash["current_metrics"]
                for k in ("cash_received_inr", "stuck_cod_inr", "cash_gst_due_inr", "credit_left_inr"):
                    Decimal(cur[k])
                # In DEC, the COD order was not settled so Stuck COD > 0
                self.assertGreater(Decimal(cur["stuck_cod_inr"]), Decimal("0.00"))
            finally:
                set_workspace_store(None)


class TestActionableAskLemon(unittest.TestCase):
    def test_approve_clean_bills_create_invoice_and_whatsapp_reminders_never_auto_mutate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _store, client = _client_in(tmp)
            try:
                today_iso = date.today().isoformat()
                # 5 clean bills from today + 1 held bill without invoice number
                for i in range(1, 6):
                    _save_bill(
                        client,
                        bill_id=f"CHAT-OK-{i}",
                        vendor_name=f"Clean Box Supplier {i}",
                        vendor_gstin=VENDOR_GSTIN,
                        invoice_no=f"CLN-00{i}",
                        invoice_date="2026-12-10",
                        received_on=today_iso,
                        founder_approved=False,
                    )
                _save_bill(
                    client,
                    bill_id="CHAT-HOLD-1",
                    vendor_name="Messy Cafe Bill",
                    vendor_gstin=VENDOR_GSTIN,
                    invoice_no="",
                    invoice_date="2026-12-10",
                    received_on=today_iso,
                    founder_approved=False,
                )

                # 1. Approve 5 clean bills from today -> preview only, DB untouched
                r_app = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Approve the 5 clean bills from today"},
                )
                self.assertEqual(r_app.status_code, 200, r_app.text)
                app_body = r_app.json()
                self.assertEqual(app_body["card_type"], "action_approve_bills")
                self.assertEqual(len(app_body["card_data"]["bill_ids"]), 5)
                self.assertGreaterEqual(len(app_body["card_data"]["held_items"]), 1)
                # Verify NOTHING was approved yet!
                ws_before = client.get("/api/v1/workspace/state").json()
                self.assertEqual(ws_before["pending_approval_count"], 6)

                # Now simulate 1-click confirm button
                r_do_app = client.post(
                    "/api/v1/workspace/bills/approve-clean",
                    json={"bill_ids": app_body["card_data"]["bill_ids"]},
                )
                self.assertEqual(r_do_app.status_code, 200, r_do_app.text)
                self.assertEqual(r_do_app.json()["approved_count"], 5)
                ws_after = client.get("/api/v1/workspace/state").json()
                self.assertEqual(ws_after["pending_approval_count"], 1)

                # 2. Create invoice command -> preview only, then confirm via /api/v1/invoices/generate
                r_inv = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Create an invoice for Aarav Retail for 10 t-shirts at ₹999"},
                )
                self.assertEqual(r_inv.status_code, 200, r_inv.text)
                inv_body = r_inv.json()
                self.assertEqual(inv_body["card_type"], "action_create_invoice")
                idata = inv_body["card_data"]
                self.assertEqual(idata["buyer_name"], "Aarav Retail")
                self.assertEqual(idata["quantity"], "10")
                self.assertEqual(idata["unit_price"], "999.00")
                self.assertEqual(idata["hsn_code"], "610910")
                self.assertEqual(idata["grand_total"], "9990.00")

                r_gen = client.post(
                    "/api/v1/invoices/generate",
                    json={
                        "invoice_no": idata["invoice_no"],
                        "invoice_date": idata["invoice_date"],
                        "supplier_name": idata["seller_name"],
                        "supplier_gstin": idata["seller_gstin"],
                        "supplier_address": "Lower Parel, Mumbai 400013",
                        "supplier_state": idata["seller_state"],
                        "buyer_name": idata["buyer_name"],
                        "buyer_state": "KA",
                        "items": [
                            {
                                "sku": "",
                                "description": idata["product_description"],
                                "hsn_code": idata["hsn_code"],
                                "quantity": idata["quantity"],
                                "mrp_inclusive": idata["unit_price"],
                                "discount_amount": "0",
                            }
                        ],
                    },
                )
                self.assertEqual(r_gen.status_code, 200, r_gen.text)
                self.assertIn("Aarav Retail", r_gen.json()["html_preview"])

                # 3. WhatsApp reminders for missing supplier in GSTR-2B
                # Save empty GSTR-2B for Dec 2026 so approved CLN-001..005 trigger WhatsApp nudges
                empty_2b = json.dumps({"data": {"rtnprd": "122026", "gstin": BRAND_GSTIN, "docdata": {}}})
                client.post("/api/v1/workspace/gstr2b/save", json={"gstr2b_json": empty_2b})
                r_wa = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Prepare WhatsApp reminders for all unpaid suppliers"},
                )
                self.assertEqual(r_wa.status_code, 200, r_wa.text)
                wa_body = r_wa.json()
                self.assertEqual(wa_body["card_type"], "action_whatsapp_reminders")
                self.assertGreaterEqual(wa_body["card_data"]["total_count"], 1)
                self.assertIn("wa.me", wa_body["card_data"]["reminders"][0]["whatsapp_url"])

                # 4. Existing read-only questions must NOT trigger action preview mode
                r_q = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "What needs my approval right now?"},
                )
                self.assertEqual(r_q.status_code, 200)
                self.assertNotEqual(r_q.json()["mode"], "deterministic_action_preview")
            finally:
                set_workspace_store(None)


class TestTrackBFrontendWiring(unittest.TestCase):
    def test_frontend_components_expose_interactive_controls(self) -> None:
        shopify_src = (
            ROOT / "frontend" / "src" / "features" / "setup" / "ShopifyConnectSection.tsx"
        ).read_text(encoding="utf-8")
        self.assertIn("Save this tax code?", shopify_src)

        filing_src = (ROOT / "frontend" / "src" / "pages" / "MonthlyFilingTab.tsx").read_text(
            encoding="utf-8"
        )
        self.assertIn("Are these the same invoice?", filing_src)
        self.assertIn("Yes, same invoice", filing_src)

        tds_src = (ROOT / "frontend" / "src" / "pages" / "TDSTab.tsx").read_text(encoding="utf-8")
        for tok in ("Download Challan 281", "Download Form 140", "Download Form 144", "Download Form 26Q"):
            self.assertIn(tok, tds_src)

        close_src = (ROOT / "frontend" / "src" / "components" / "MonthlyCloseBar.tsx").read_text(
            encoding="utf-8"
        )
        self.assertIn("Monthly Close", close_src)
        cash_src = (
            ROOT / "frontend" / "src" / "components" / "CashDashboardSection.tsx"
        ).read_text(encoding="utf-8")
        for metric in ("Cash Received", "Stuck COD", "Cash GST Due", "Credit Left"):
            self.assertIn(metric, cash_src)

        chat_cards_src = (
            ROOT / "frontend" / "src" / "components" / "ChatActionCards.tsx"
        ).read_text(encoding="utf-8")
        self.assertIn("Confirm & approve", chat_cards_src)
        self.assertIn("Make invoice", chat_cards_src)
        self.assertIn("Copy all", chat_cards_src)


class TestTrackBAuditRegressions(unittest.TestCase):
    def test_gstr2b_near_match_never_bypasses_approval_validates_portal_inv_and_dedups_nudge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _store, client = _client_in(tmp)
            try:
                # Save an UNAPPROVED pending bill with a typo vs GSTR-2B
                _save_bill(
                    client,
                    bill_id="NM-UNAPP-1",
                    vendor_name="Apex Packaging Pvt Ltd",
                    vendor_gstin=VENDOR_GSTIN,
                    invoice_no="APX-042",
                    invoice_date="2026-12-10",
                    founder_approved=False,
                )
                # Also save an approved bill to test inbox nudge dedup vs dismissal
                _save_bill(
                    client,
                    bill_id="NM-APP-2",
                    vendor_name="Apex Packaging Pvt Ltd",
                    vendor_gstin=VENDOR_GSTIN,
                    invoice_no="APX-100",
                    invoice_date="2026-12-11",
                    founder_approved=True,
                )
                g2b_json = json.dumps(
                    {
                        "data": {
                            "rtnprd": "122026",
                            "gstin": BRAND_GSTIN,
                            "docdata": {
                                "b2b": [
                                    {
                                        "ctin": VENDOR_GSTIN,
                                        "trdnm": "Apex Packaging Pvt Ltd",
                                        "inv": [
                                            {
                                                "inum": "APX-058",
                                                "dt": "10-12-2026",
                                                "val": 11800.00,
                                                "pos": "27",
                                                "rchrg": "N",
                                                "itcavl": "Y",
                                                "items": [
                                                    {
                                                        "txval": 10000.00,
                                                        "rt": 18,
                                                        "igst": 0.00,
                                                        "cgst": 900.00,
                                                        "sgst": 900.00,
                                                        "cess": 0.00,
                                                    }
                                                ],
                                            },
                                            {
                                                "inum": "APX-109",
                                                "dt": "11-12-2026",
                                                "val": 11800.00,
                                                "pos": "27",
                                                "rchrg": "N",
                                                "itcavl": "Y",
                                                "items": [
                                                    {
                                                        "txval": 10000.00,
                                                        "rt": 18,
                                                        "igst": 0.00,
                                                        "cgst": 900.00,
                                                        "sgst": 900.00,
                                                        "cess": 0.00,
                                                    }
                                                ],
                                            },
                                        ],
                                    }
                                ]
                            },
                        }
                    }
                )
                sug_app = GSTR2BNearMatchSuggestion(
                    supplier_gstin=VENDOR_GSTIN,
                    supplier_name="Apex Packaging Pvt Ltd",
                    books_invoice_no="APX-100",
                    gstr2b_invoice_no="APX-109",
                    books_invoice_date=date(2026, 12, 11),
                    gstr2b_invoice_date=date(2026, 12, 11),
                    date_diff_days=0,
                    books_taxable=Decimal("10000.00"),
                    gstr2b_taxable=Decimal("10000.00"),
                    books_tax=Decimal("1800.00"),
                    gstr2b_tax=Decimal("1800.00"),
                    taxable_diff=Decimal("0.00"),
                    total_diff=Decimal("0.00"),
                    tax_diff=Decimal("0.00"),
                    probability=Decimal("0.93"),
                    reason="Typo match",
                )
                with patch(
                    "src.api.routers.workspace.attach_gstr2b_near_match_suggestions",
                    side_effect=lambda rec: rec.model_copy(
                        update={"near_match_suggestions": (sug_app,)}
                    ),
                ):
                    client.post("/api/v1/workspace/gstr2b/save", json={"gstr2b_json": g2b_json})

                # While near-match is active for APX-100, contradictory WhatsApp nudge for APX-100 is suppressed
                inbox1 = client.get("/api/v1/founder/inbox").json()
                nudges1 = [
                    it
                    for it in inbox1["items"]
                    if it["action_kind"] == "copy_whatsapp"
                    and it["action_payload"].get("invoice_no") == "APX-100"
                ]
                self.assertEqual(len(nudges1), 0)

                # Dismissing near-match immediately restores the WhatsApp nudge for APX-100
                r_dis = client.post(
                    "/api/v1/workspace/gstr2b/near-match/confirm",
                    json={
                        "supplier_gstin": VENDOR_GSTIN,
                        "books_invoice_no": "APX-100",
                        "gstr2b_invoice_no": "APX-109",
                        "decision": "dismiss",
                        "return_period": "122026",
                    },
                )
                self.assertEqual(r_dis.status_code, 200)
                inbox2 = client.get("/api/v1/founder/inbox").json()
                nudges2 = [
                    it
                    for it in inbox2["items"]
                    if it["action_kind"] == "copy_whatsapp"
                    and it["action_payload"].get("invoice_no") == "APX-100"
                ]
                self.assertEqual(len(nudges2), 1)

                # Fabricated portal invoice not in ONLY_IN_2B must be rejected (422)
                r_fake = client.post(
                    "/api/v1/workspace/gstr2b/near-match/confirm",
                    json={
                        "supplier_gstin": VENDOR_GSTIN,
                        "books_invoice_no": "APX-042",
                        "gstr2b_invoice_no": "FAKE-INV-999",
                        "decision": "confirm",
                        "return_period": "122026",
                    },
                )
                self.assertEqual(r_fake.status_code, 422)

                # Confirming near-match on an UNAPPROVED bill updates invoice_no WITHOUT bypassing approval
                r_unapp = client.post(
                    "/api/v1/workspace/gstr2b/near-match/confirm",
                    json={
                        "supplier_gstin": VENDOR_GSTIN,
                        "books_invoice_no": "APX-042",
                        "gstr2b_invoice_no": "APX-058",
                        "decision": "confirm",
                        "return_period": "122026",
                    },
                )
                self.assertEqual(r_unapp.status_code, 200, r_unapp.text)
                self.assertFalse(r_unapp.json()["founder_approved"])
                pending_match = [
                    b
                    for b in r_unapp.json()["workspace"]["pending_bills"]
                    if b["bill_id"] == "NM-UNAPP-1"
                ]
                self.assertEqual(len(pending_match), 1)
                self.assertEqual(pending_match[0]["draft"]["invoice_no"], "APX-058")
                self.assertFalse(pending_match[0]["draft"]["founder_approved"])
            finally:
                set_workspace_store(None)

    def test_tds_meta_india_historical_fy_sec195_treaty_and_gstin_candidate_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _store, client = _client_in(tmp)
            try:
                # 1. Historical FY 2024-25 Sec 194J bill (₹28,000) -> old limit is ₹30,000 (approaching!)
                r_old = client.post(
                    "/api/v1/tds/register/entries",
                    json={
                        "section": "194J_PROF",
                        "vendor_name": "Legacy CA Firm",
                        "vendor_pan": "AABCL9988A",
                        "deductee_type": "company",
                        "invoice_no": "CA-2425-1",
                        "invoice_date": "2024-11-10",
                        "invoice_taxable_inr": "28000.00",
                    },
                )
                self.assertEqual(r_old.status_code, 200, r_old.text)
                ov_old = client.get("/api/v1/tds/overview?financial_year=2024-25").json()
                self.assertEqual(len(ov_old["vendor_rows"]), 1)
                self.assertEqual(ov_old["vendor_rows"][0]["threshold_limit_inr"], "30000.00")
                self.assertEqual(ov_old["vendor_rows"][0]["warning_level"], "approaching")

                # 2. Meta India pre-pay check auto-detects META_INDIA (gross payable + ad-credit note)
                r_meta = client.post(
                    "/api/v1/tds/pre-pay-check",
                    json={
                        "section": "194C",
                        "vendor_name": "Meta India",
                        "vendor_pan": "AABCM1234A",
                        "deductee_type": "company",
                        "invoice_date": "2026-12-10",
                        "invoice_taxable_inr": "40000.00",
                    },
                )
                self.assertEqual(r_meta.status_code, 200, r_meta.text)
                meta_calc = r_meta.json()["calculation"]
                self.assertEqual(meta_calc["vendor_kind"], "meta_india")
                self.assertEqual(meta_calc["net_payable_to_vendor"], meta_calc["gross_invoice_inr"])
                self.assertIn("ad credits", meta_calc["form_16a_meta_credit_note"].lower())

                # 3. Sec 195 pre-pay check accepts optional DTAA treaty rate
                r_195 = client.post(
                    "/api/v1/tds/pre-pay-check",
                    json={
                        "section": "195",
                        "vendor_name": "Figma Inc",
                        "vendor_pan_available": False,
                        "deductee_type": "foreign_non_resident",
                        "invoice_date": "2026-12-10",
                        "invoice_taxable_inr": "50000.00",
                        "sec_195_treaty_rate": "0.10",
                    },
                )
                self.assertEqual(r_195.status_code, 200, r_195.text)
                self.assertEqual(r_195.json()["calculation"]["total_tds_payable"], "5000.00")

                # 4. Indian GST-registered supplier named "Shopify India" is NOT flagged as Sec 195
                _save_bill(
                    client,
                    bill_id="IND-SHP-1",
                    vendor_name="Shopify India Services Pvt Ltd",
                    vendor_gstin=VENDOR_GSTIN,
                    invoice_no="SHPI-01",
                    invoice_date="2026-12-10",
                    founder_approved=True,
                )
                ov_now = client.get("/api/v1/tds/overview?financial_year=2026-27").json()
                ind_cands = [c for c in ov_now["candidate_bills"] if c["bill_id"] == "IND-SHP-1"]
                for c in ind_cands:
                    self.assertNotEqual(c["suggested_section"], "195")
            finally:
                set_workspace_store(None)

    def test_monthly_dashboard_multi_company_isolation_and_zero_bill_close(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store, client = _client_in(tmp)
            try:
                # Company A has Dec 2026 sales + clean bank recon + empty GSTR-2B (zero bills)
                shopify_csv = "\n".join(
                    [
                        "Name,Created at,Financial Status,Fulfillment Status,Payment Method,Shipping Name,Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Currency,Lineitem quantity,Lineitem name,Lineitem price,Lineitem sku,Notes",
                        "MCA-1,2026-12-10 10:00:00 +0530,paid,fulfilled,Razorpay,Meera Roy,Maharashtra,2000.00,0.00,0.00,100.00,2100.00,INR,2,Cotton Tee,1050.00,TEE-1,",
                    ]
                )
                shiprocket_csv = "\n".join(
                    [
                        "Channel Order ID,AWB Code,Courier Company,Status,Payment Mode,Order Total,COD Amount,Remitted Amount,Remittance UTR,Remittance Date,Forward Freight,RTO Freight,Weight Discrepancy,Shipped Date,RTO Delivered Date",
                        "MCA-1,AWB-M1,Delhivery,Delivered,Prepaid,2100.00,0.00,0.00,,,0.00,0.00,0.00,2026-12-10,",
                    ]
                )
                razorpay_csv = "\n".join(
                    [
                        "entity_id,order_receipt,type,amount,fee,tax,credit,settlement_utr,settled_at",
                        "pay_MCA1,MCA-1,payment,2100.00,0.00,0.00,2100.00,RZP20261212001,2026-12-12",
                    ]
                )
                r_s = client.post(
                    "/api/v1/workspace/sales/save",
                    json={
                        "seller_state": "MH",
                        "shopify_csv": shopify_csv,
                        "shiprocket_csv": shiprocket_csv,
                        "razorpay_csv": razorpay_csv,
                    },
                )
                self.assertEqual(r_s.status_code, 200, r_s.text)
                empty_2b = json.dumps({"data": {"rtnprd": "122026", "gstin": BRAND_GSTIN, "docdata": {}}})
                client.post("/api/v1/workspace/gstr2b/save", json={"gstr2b_json": empty_2b})

                comp_a_id = store.get_active_company_id()
                dash_a_before = client.get(
                    f"/api/v1/workspace/monthly-dashboard?return_period=122026&company_id={comp_a_id}"
                ).json()
                self.assertEqual(dash_a_before["current_metrics"]["cash_gst_due_inr"], "100.00")
                # Zero-bill month with clean compiled return marks Bills step done
                self.assertEqual(dash_a_before["close_bar"]["steps"][0]["status"], "done")

                # Create and switch to Company B (empty books)
                r_b = client.post(
                    "/api/v1/workspace/companies",
                    json={
                        "brand_name": "Second Brand Pvt Ltd",
                        "brand_gstin": "29AABCS1234D1Z5",
                        "brand_state": "KA",
                        "entity_type": "private_limited",
                        "prior_fy_turnover_inr": "10000000.00",
                    },
                )
                self.assertEqual(r_b.status_code, 200, r_b.text)
                comp_b_id = r_b.json()["company"]["company_id"]

                # Query Company A explicitly while Company B is active -> MUST still return Company A's ₹100.00 GST due!
                dash_a_isolated = client.get(
                    f"/api/v1/workspace/monthly-dashboard?return_period=122026&company_id={comp_a_id}"
                ).json()
                dash_b = client.get(
                    f"/api/v1/workspace/monthly-dashboard?return_period=122026&company_id={comp_b_id}"
                ).json()
                self.assertEqual(dash_a_isolated["current_metrics"]["cash_gst_due_inr"], "100.00")
                self.assertEqual(dash_b["current_metrics"]["cash_gst_due_inr"], "0.00")
            finally:
                set_workspace_store(None)

    def test_chat_actions_polite_phrasing_ist_midnight_numeric_buyer_and_overflow_safety(self) -> None:
        from src.api.chat_actions import _bill_is_today
        from src.schemas import PurchaseBillDraft, PurchaseBillResult, SafeEndState, StoredPurchaseBill

        # IST midnight check: 2026-12-23T20:30:00+00:00 is 2026-12-24 02:00 IST!
        dummy_draft = PurchaseBillDraft(bill_id="IST-1", vendor_name="Test", invoice_no="I-1")
        dummy_bill = StoredPurchaseBill.model_construct(
            bill_id="IST-1",
            draft=dummy_draft,
            result=PurchaseBillResult.model_construct(safe_end_state=SafeEndState.NEEDS_REVIEW),
            updated_at="2026-12-23T20:30:00+00:00",
        )
        self.assertTrue(_bill_is_today(dummy_bill, date(2026, 12, 24)))
        self.assertFalse(_bill_is_today(dummy_bill, date(2026, 12, 23)))

        with tempfile.TemporaryDirectory() as tmp:
            _store, client = _client_in(tmp)
            try:
                _save_bill(
                    client,
                    bill_id="POL-1",
                    vendor_name="Clean Supplier",
                    vendor_gstin=VENDOR_GSTIN,
                    invoice_no="POL-001",
                    invoice_date="2026-12-10",
                    received_on=default_today_ist().isoformat(),
                    founder_approved=False,
                )

                # Polite imperative works
                r_pol = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Can you approve the clean bills from today?"},
                )
                self.assertEqual(r_pol.status_code, 200)
                self.assertEqual(r_pol.json()["card_type"], "action_approve_bills")
                self.assertEqual(r_pol.json()["card_data"]["bill_ids"], ["POL-1"])

                # Polite B2B invoice with numeric company name ("Studio 42")
                r_b2b = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Could you create a B2B invoice for Studio 42 for 5 hoodies at ₹1,500?"},
                )
                self.assertEqual(r_b2b.status_code, 200)
                self.assertEqual(r_b2b.json()["card_type"], "action_create_invoice")
                self.assertEqual(r_b2b.json()["card_data"]["buyer_name"], "Studio 42")
                self.assertEqual(r_b2b.json()["card_data"]["quantity"], "5")
                self.assertEqual(r_b2b.json()["card_data"]["unit_price"], "1500.00")

                # Reversed order ("10 t-shirts at ₹999 for Aarav Retail")
                r_rev = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Create an invoice for 10 t-shirts at ₹999 for Aarav Retail"},
                )
                self.assertEqual(r_rev.status_code, 200)
                self.assertEqual(r_rev.json()["card_data"]["buyer_name"], "Aarav Retail")

                # Huge overflow numbers must NEVER 500
                r_ovf = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Create an invoice for Big Buyer for 999999999 t-shirts at ₹999999999999"},
                )
                self.assertEqual(r_ovf.status_code, 200)
                self.assertEqual(r_ovf.json()["card_type"], "action_create_invoice")
                self.assertEqual(r_ovf.json()["safe_end_state"], "needs_review")

                # Real questions must still NOT trigger action preview
                for real_q in (
                    "Should I approve my bills?",
                    "How do I create an invoice?",
                    "Can I claim GST on lunch?",
                ):
                    rq = client.post("/api/v1/founder/assist", json={"question": real_q})
                    self.assertEqual(rq.status_code, 200)
                    self.assertNotEqual(rq.json()["mode"], "deterministic_action_preview", real_q)
            finally:
                set_workspace_store(None)


if __name__ == "__main__":
    unittest.main()
