"""Regression tests for the independent audit of the 12 founder features (24 Dec 2026).

Each test is a case that went wrong before: files that were not saved, answers that could not be
taken back, a month that could never close, reminders sent twice, and a store sign-in that could
be sent to another shop.
"""

from __future__ import annotations

import io
import json
import tempfile
import unittest
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx

from checks.fixed_day import today_is
from src.ai.shiprocket_client import ShiprocketClient
from src.ai.shopify_graphql import ShopifyGraphQLClient
from src.api.deps import set_shopify_client
from src.api.main import set_workspace_store
from src.ingest.shiprocket_csv import is_customer_return
from src.engine.vendor_reminders import india_day, nudge_status_for
from src.ingest.excel_xlsx import ExcelParseError, spreadsheet_bytes_to_csv
from src.ingest.live_adapters import parse_shopify_graphql_orders
from tests.test_interactive_features import (
    VENDOR_GSTIN,
    _client_in,
    _gstr2b_doc_json,
    _save_bill,
)

SHOPIFY_HEADER = (
    "Name,Created at,Financial Status,Fulfillment Status,Payment Method,Shipping Name,"
    "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Currency,"
    "Lineitem quantity,Lineitem name,Lineitem price,Lineitem sku,Notes"
)
COURIER_HEADER = (
    "Channel Order ID,AWB Code,Courier Company,Status,Payment Mode,Order Total,COD Amount,"
    "Remitted Amount,Remittance UTR,Remittance Date,Forward Freight,RTO Freight,"
    "Weight Discrepancy,Shipped Date,RTO Delivered Date"
)
PAYOUT_HEADER = "entity_id,order_receipt,type,amount,fee,tax,credit,settlement_utr,settled_at"
BANK_CSV = (
    "Date,Narration,Chq/Ref No,Value Date,Withdrawal Amt,Deposit Amt,Closing Balance\n"
    "01/12/26,UPI TRANSFER SALARY RAVI,SAL1,01/12/26,5000.00,,95000.00\n"
    "12/12/26,NEFT RAZORPAY SOFTWARE RZP1212,RZP1212,12/12/26,,2100.00,97100.00\n"
)
APEX = "Apex Packaging Pvt Ltd"


class _AppCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._day = today_is(date(2027, 1, 12))
        self._day.__enter__()
        self.store, self.client = _client_in(self._tmp.name)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._day.__exit__(None, None, None)
        self._tmp.cleanup()

    def save_sales(self, **files: str) -> httpx.Response:
        body = {"seller_state": "MH", "shopify_csv": "", "shiprocket_csv": "", "razorpay_csv": ""}
        return self.client.post("/api/v1/workspace/sales/save", json={**body, **files})

    def dashboard_steps(self) -> dict[str, dict[str, object]]:
        body = self.client.get("/api/v1/workspace/monthly-dashboard?return_period=122026").json()
        return {step["key"]: step for step in body["close_bar"]["steps"]}

    def bill(self, bill_id: str) -> dict[str, object]:
        state = self.client.get("/api/v1/workspace/state").json()
        return next(
            b for b in [*state["pending_bills"], *state["verified_bills"]] if b["bill_id"] == bill_id
        )


class TestUploads(_AppCase):
    def test_courier_file_alone_is_matched_to_orders_already_saved(self) -> None:
        courier = f"{COURIER_HEADER}\nA-1,AWB1,Delhivery,Delivered,COD,1050.00,1050.00,1050.00,UTR9,2026-12-15,60.00,0.00,0.00,2026-12-06,"
        too_early = self.save_sales(shiprocket_csv=courier)
        self.assertEqual(too_early.status_code, 422)
        self.assertNotIn("summary", too_early.json())

        order = f"{SHOPIFY_HEADER}\nA-1,2026-12-05 10:00:00 +0530,pending,fulfilled,Cash on Delivery (COD),Diya,Maharashtra,1000.00,0.00,0.00,50.00,1050.00,INR,1,Cotton Tee,1050.00,TEE-1,"
        before = self.save_sales(shopify_csv=order).json()["summary"]
        self.assertEqual(before["cod_remitted_total"], "0.00")
        after = self.save_sales(shiprocket_csv=courier).json()
        self.assertEqual(after["return_period"], "122026")
        self.assertEqual(after["summary"]["cod_remitted_total"], "1050.00")
        self.assertEqual(after["summary"]["total_orders"], 1)

    def test_bank_text_and_web_tables_named_xls_are_read(self) -> None:
        tab_text = BANK_CSV.replace(",", "\t").encode()
        cells = "".join(
            "<tr>" + "".join(f"<td>{cell}</td>" for cell in line.split(",")) + "</tr>"
            for line in BANK_CSV.splitlines()
        )
        web_page = f"<html><body><table>{cells}</table></body></html>".encode()
        for name, raw in (("a.xls", tab_text), ("b.xls", web_page), ("c.tsv", tab_text)):
            with self.subTest(name=name):
                res = self.client.post(
                    "/api/v1/banking/upload-csv",
                    files={"file": (name, raw, "application/octet-stream")},
                )
                body = res.json()
                self.assertEqual((body.get("result") or body)["rows_processed"], 2, res.text)

    def test_real_old_excel_and_junk_are_still_refused(self) -> None:
        with self.assertRaises(ExcelParseError) as old:
            spreadsheet_bytes_to_csv(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1rest")
        self.assertEqual(old.exception.code, "LEGACY_XLS_UNSUPPORTED")
        for junk in (b"", b"\x00\x01\x02,\t", b"just words"):
            with self.subTest(junk=junk), self.assertRaises(ExcelParseError):
                spreadsheet_bytes_to_csv(junk)


class TestBillEdits(_AppCase):
    def _approve(self, bill_id: str, **body: object) -> httpx.Response:
        return self.client.post(f"/api/v1/workspace/bills/{bill_id}/approve", json=body)

    def test_an_answer_can_be_taken_back(self) -> None:
        _save_bill(self.client, bill_id="B1", vendor_name=APEX, vendor_gstin=VENDOR_GSTIN,
                   invoice_no="APX/1", invoice_date="2026-12-08")
        self._approve("B1", founder_category="other_overhead", rcm_choice="none",
                      buyer_gstin_on_bill=True)
        self.assertEqual(self.bill("B1")["draft"]["founder_category"], "other_overhead")

        self._approve("B1", clear_choices=["founder_category", "rcm_choice", "buyer_gstin_on_bill"])
        draft = self.bill("B1")["draft"]
        self.assertIsNone(draft["founder_category"])
        self.assertIsNone(draft["rcm_choice"])
        self.assertIsNone(draft["buyer_gstin_on_bill"])

    def test_history_is_in_plain_words(self) -> None:
        _save_bill(self.client, bill_id="B1", vendor_name=APEX, vendor_gstin=VENDOR_GSTIN,
                   invoice_no="APX/1", invoice_date="2026-12-08")
        self._approve("B1", founder_category="inventory_goods", description="New boxes")
        events = self.client.get("/api/v1/workspace/bills/B1/history").json()["events"]
        text = " ".join(event["detail"] for event in events)
        self.assertIn("Category from blank to Stock", text)
        self.assertIn("Ready in your books. GST credit ₹1,800.", text)
        for jargon in ("auto_verified", "needs_review", "ITC", "inventory_goods", "B1"):
            self.assertNotIn(jargon, text)

    def test_a_ready_bill_edited_into_a_problem_is_saved_and_says_so(self) -> None:
        _save_bill(self.client, bill_id="B1", vendor_name=APEX, vendor_gstin=VENDOR_GSTIN,
                   invoice_no="APX/1", invoice_date="2026-12-08")
        res = self._approve("B1", total_amount="99999.00")
        self.assertEqual(res.status_code, 422)
        self.assertIn("plain_english_summary", res.json()["bill"])
        self.assertEqual(self.bill("B1")["draft"]["total_amount"], "99999.00")
        self.assertNotEqual(self.bill("B1")["result"]["safe_end_state"], "auto_verified")

    def test_bulk_approval_takes_its_yes_back_from_a_bill_that_stays_open(self) -> None:
        for number in (1, 2):
            _save_bill(self.client, bill_id=f"B{number}", vendor_name=APEX,
                       vendor_gstin=VENDOR_GSTIN, invoice_no=f"APX/{number}",
                       invoice_date="2026-12-08", founder_approved=False)
        real = type(self.store.bills).reconcile_and_sync_bills
        calls: list[int] = []

        def holds_the_second(repo, conn, **kwargs):  # type: ignore[no-untyped-def]
            drafts = real(repo, conn, **kwargs)
            calls.append(1)
            if len(calls) == 1:
                row = conn.execute("SELECT result_json FROM purchase_bills WHERE bill_id='B2'").fetchone()
                held = {**json.loads(row[0]), "safe_end_state": "needs_review"}
                conn.execute(
                    "UPDATE purchase_bills SET result_json=?, safe_end_state='needs_review' WHERE bill_id='B2'",
                    (json.dumps(held),),
                )
            return drafts

        with patch.object(type(self.store.bills), "reconcile_and_sync_bills", holds_the_second):
            body = self.client.post(
                "/api/v1/workspace/bills/approve-clean", json={"bill_ids": ["B1", "B2"]}
            ).json()
        self.assertEqual(body["approved_count"], 1)
        self.assertFalse(self.bill("B2")["draft"]["founder_approved"])
        self.assertTrue(self.bill("B1")["draft"]["founder_approved"])


class TestMonthlyClose(_AppCase):
    def test_a_month_with_salary_lines_and_a_late_supplier_can_be_closed(self) -> None:
        self.save_sales(
            shopify_csv=f"{SHOPIFY_HEADER}\nM-1,2026-12-10 10:00:00 +0530,paid,fulfilled,Razorpay,Meera,Maharashtra,2000.00,0.00,0.00,100.00,2100.00,INR,2,Cotton Tee,1050.00,TEE-1,",
            shiprocket_csv=f"{COURIER_HEADER}\nM-1,AWB1,Delhivery,Delivered,Prepaid,2100.00,0.00,0.00,,,0.00,0.00,0.00,2026-12-10,",
            razorpay_csv=f"{PAYOUT_HEADER}\npay_1,M-1,payment,2100.00,0.00,0.00,2100.00,RZP1212,2026-12-12",
        )
        _save_bill(self.client, bill_id="B1", vendor_name=APEX, vendor_gstin=VENDOR_GSTIN,
                   invoice_no="APX/1", invoice_date="2026-12-08")
        _save_bill(self.client, bill_id="B2", vendor_name=APEX, vendor_gstin=VENDOR_GSTIN,
                   invoice_no="ZZTOP-777", invoice_date="2026-12-18", taxable="4000.00",
                   cgst="360.00", sgst="360.00")
        self.client.post(
            "/api/v1/workspace/gstr2b/save",
            json={"gstr2b_json": _gstr2b_doc_json(invoice_no="APX/1", dt_str="08-12-2026")},
        )
        self.client.post(
            "/api/v1/banking/upload-csv", files={"file": ("b.csv", BANK_CSV.encode(), "text/csv")}
        )
        steps = self.dashboard_steps()
        self.assertEqual(steps["bank"]["status"], "done")
        self.assertIn("1 for your CA", str(steps["bank"]["detail"]))
        self.assertEqual(steps["portal_match"]["detail"], "1 supplier to remind")
        self.assertNotEqual(steps["ready_for_ca"]["status"], "done")

        self.client.post(
            "/api/v1/workspace/reminders/vendors/log",
            json={"items": [{"return_period": "122026", "vendor_gstin": VENDOR_GSTIN,
                             "vendor_name": APEX, "invoice_no": "ZZTOP-777",
                             "channel": "whatsapp", "stuck_itc": "720.00"}]},
        )
        # The log is stamped with the real clock, so read the board as a fresh reminder.
        with patch("src.engine.vendor_reminders.nudge_status_for", return_value="nudged"):
            steps = self.dashboard_steps()
        self.assertEqual(steps["portal_match"]["detail"], "₹720 waits for 1 supplier")
        self.assertEqual(steps["ready_for_ca"]["status"], "done")

        pack = self.client.get("/api/v1/export/ca-audit-pack/122026")
        with zipfile.ZipFile(io.BytesIO(pack.content)) as files:
            lines = files.read("02_registers/bank_lines_to_sort_122026.csv").decode()
        self.assertIn("SALARY RAVI", lines)
        self.assertNotIn("RAZORPAY", lines)

    def test_an_expected_payout_that_never_came_keeps_the_bank_step_open(self) -> None:
        self.save_sales(
            shopify_csv=f"{SHOPIFY_HEADER}\nM-1,2026-12-10 10:00:00 +0530,paid,fulfilled,Razorpay,Meera,Maharashtra,2000.00,0.00,0.00,100.00,2100.00,INR,2,Cotton Tee,1050.00,TEE-1,",
            razorpay_csv=f"{PAYOUT_HEADER}\npay_1,M-1,payment,2100.00,0.00,0.00,2100.00,RZP9999,2026-12-12",
        )
        bank = (
            "Date,Narration,Chq/Ref No,Value Date,Withdrawal Amt,Deposit Amt,Closing Balance\n"
            "01/12/26,UPI ONE,U1,01/12/26,100.00,,900.00\n"
            "30/12/26,UPI TWO,U2,30/12/26,100.00,,800.00\n"
        )
        self.client.post(
            "/api/v1/banking/upload-csv", files={"file": ("b.csv", bank.encode(), "text/csv")}
        )
        step = self.dashboard_steps()["bank"]
        self.assertEqual(step["status"], "warning")
        self.assertEqual(step["detail"], "1 payout not in the bank")


class TestWhatToPayTheVendor(_AppCase):
    def _check(self, **body: object) -> dict[str, object]:
        payment = {"section": "194I_LAND", "vendor_name": "Sharma Properties",
                   "vendor_pan_available": False, "invoice_date": "2026-12-24",
                   "invoice_taxable_inr": "60000.00", **body}
        return self.client.post("/api/v1/tds/pre-pay-check", json=payment).json()

    def test_a_landlord_who_charged_no_gst_is_not_paid_any(self) -> None:
        saved = self.client.post(
            "/api/v1/workspace/bills/save",
            json={"draft": {
                "bill_id": "RENT1", "source": "pdf_digital", "vendor_name": "Sharma Properties",
                "vendor_gstin": "", "invoice_no": "R-12", "invoice_date": "2026-12-24",
                "description": "Office rent for December", "taxable_value": "60000.00",
                "cgst": "0.00", "sgst": "0.00", "igst": "0.00", "total_amount": "60000.00",
                "confidence": "1.00", "founder_approved": True}},
        )
        self.assertIn(saved.status_code, (200, 422), saved.text)
        body = self._check(invoice_no="R-12")
        # 60,000 less 20% TDS (no PAN). The 18% GST goes to the government, not to the landlord.
        self.assertEqual(body["calculation"]["total_tds_payable"], "12000.00")
        self.assertEqual(body["calculation"]["net_payable_to_vendor"], "48000.00")
        self.assertIn("Pay ₹48,000 to the vendor", body["warning_detail"])

    def test_a_guessed_gst_is_said_out_loud(self) -> None:
        body = self._check()
        self.assertEqual(body["calculation"]["net_payable_to_vendor"], "58800.00")
        self.assertIn("If the bill has no GST, pay ₹48,000.", body["warning_detail"])
        known = self._check(gst_rate="0.18")
        self.assertNotIn("If the bill has no GST", known["warning_detail"])


class TestReminders(_AppCase):
    def _supplier_is_missing(self) -> None:
        _save_bill(self.client, bill_id="B1", vendor_name=APEX, vendor_gstin=VENDOR_GSTIN,
                   invoice_no="ZZTOP-1", invoice_date="2026-12-08")
        self.client.post(
            "/api/v1/workspace/gstr2b/save",
            json={"gstr2b_json": _gstr2b_doc_json(invoice_no="OTHER-9", dt_str="20-12-2026",
                                                  txval=77.0, camt=7.0, samt=7.0)},
        )

    def _ask(self, question: str) -> dict[str, object]:
        return self.client.post("/api/v1/founder/assist", json={"question": question}).json()

    def test_a_reminder_after_midnight_belongs_to_the_new_day_in_india(self) -> None:
        self.assertEqual(india_day("2026-12-23T20:30:00+00:00"), date(2026, 12, 24))
        self.assertEqual(
            nudge_status_for("2026-12-23T20:30:00+00:00", date(2026, 12, 26)), "nudged"
        )
        self.assertEqual(
            nudge_status_for("2026-12-23T20:30:00+00:00", date(2026, 12, 27)), "needs_followup"
        )

    def test_chat_does_not_offer_to_remind_the_same_supplier_twice(self) -> None:
        self._supplier_is_missing()
        card = self._ask("Prepare WhatsApp reminders for all unpaid suppliers")
        reminders = card["card_data"]["reminders"]
        self.assertEqual([r["vendor_name"] for r in reminders], [APEX])
        self.assertEqual(reminders[0]["invoices"][0]["invoice_no"], "ZZTOP-1")

        with patch("src.engine.vendor_reminders.nudge_status_for", return_value="nudged"):
            again = self.client.post(
                "/api/v1/workspace/reminders/vendors/log",
                json={"items": [{**reminders[0]["invoices"][0], "vendor_gstin": VENDOR_GSTIN,
                                 "vendor_name": APEX, "channel": "whatsapp"}]},
            )
            self.assertEqual(again.status_code, 200, again.text)
            card = self._ask("Prepare WhatsApp reminders for all unpaid suppliers")
        self.assertEqual(card["card_data"]["reminders"], [])
        self.assertIn("already reminded every supplier", card["reply"])

    def test_asking_about_deadlines_is_not_asking_about_suppliers(self) -> None:
        self._supplier_is_missing()
        for question in ("Show my GST filing reminders", "Show reminders for the TDS due date"):
            with self.subTest(question=question):
                self.assertNotEqual(
                    self._ask(question).get("card_type"), "action_whatsapp_reminders"
                )

    def test_deadline_text_counts_only_the_month_it_is_about(self) -> None:
        _save_bill(self.client, bill_id="NOV", vendor_name=APEX, vendor_gstin=VENDOR_GSTIN,
                   invoice_no="N-1", invoice_date="2026-11-08", founder_approved=False)
        _save_bill(self.client, bill_id="DEC", vendor_name=APEX, vendor_gstin=VENDOR_GSTIN,
                   invoice_no="D-1", invoice_date="2026-12-08", founder_approved=False)
        self.client.post(
            "/api/v1/tds/register/entries",
            json={"section": "194J_PROF", "vendor_name": "Rao & Co", "vendor_pan": "AAAPR1234A",
                  "deductee_type": "individual_huf", "invoice_no": "R-1",
                  "invoice_date": "2026-12-10", "invoice_taxable_inr": "60000.00"},
        )
        nudges = self.client.get(
            "/api/v1/workspace/reminders/deadlines", params={"as_of": "2027-01-15"}
        ).json()["active_nudges"]
        gst = next(n for n in nudges if n["kind"] == "gstr3b_20th")
        self.assertIn("1 December 2026 bill waits", gst["description"])
        nudges = self.client.get(
            "/api/v1/workspace/reminders/deadlines", params={"as_of": "2027-01-05"}
        ).json()["active_nudges"]
        tds = next(n for n in nudges if n["kind"] == "tds_7th")
        self.assertIn("₹6,000", tds["description"])


class TestChatInvoice(_AppCase):
    def _card(self, question: str) -> dict[str, object]:
        return self.client.post("/api/v1/founder/assist", json={"question": question}).json()

    def test_state_codes_are_the_ones_the_form_knows(self) -> None:
        for place, code in (("Odisha", "OD"), ("Lakshadweep", "LD"), ("Kolkata", "WB")):
            with self.subTest(place=place):
                data = self._card(
                    f"Create an invoice for Aarav Retail in {place} for 10 t-shirts at ₹999"
                )["card_data"]
                self.assertEqual(data["buyer_state"], code)
                self.assertFalse(data["state_assumed"])
                self.assertEqual(data["supply_type"], "inter_state")

    def test_a_state_nobody_named_is_said_out_loud(self) -> None:
        card = self._card("Create an invoice for Aarav Retail for 10 t-shirts at ₹999")
        self.assertTrue(card["card_data"]["state_assumed"])
        self.assertIn("did not name the customer's state", card["reply"])


class TestLiveShopify(_AppCase):
    def setUp(self) -> None:
        super().setUp()
        self._config = Path(self._tmp.name) / "config"
        self._config.mkdir()
        self._env = patch.dict(
            "os.environ",
            {"LEMON_DATA_DIR": str(self._config), "LEMON_OFFLINE_MODE": "0",
             "SHOPIFY_SHOP_DOMAIN": "kaya.myshopify.com", "SHOPIFY_ADMIN_TOKEN": "test-token",
             "SHOPIFY_CLIENT_ID": "", "SHOPIFY_CLIENT_SECRET": ""},
        )
        self._ring = patch("src.secrets.is_keyring_available", return_value=False)
        self._env.start()
        self._ring.start()

    def tearDown(self) -> None:
        set_shopify_client(None)
        self._ring.stop()
        self._env.stop()
        super().tearDown()

    @staticmethod
    def _node(name: str, created: str, refund: str = "") -> dict[str, object]:
        money = {"shopMoney": {"amount": "1050.00", "currencyCode": "INR"}}
        return {
            "id": f"gid://shopify/Order/{name}", "name": name, "createdAt": created,
            "displayFinancialStatus": "PAID", "displayFulfillmentStatus": "FULFILLED",
            "totalPriceSet": money, "currentTotalPriceSet": money,
            "shippingAddress": {"provinceCode": "MH", "countryCodeV2": "IN"},
            "lineItems": {"nodes": []}, "refunds": [], "transactions": [],
        }

    def test_the_saved_sign_in_is_never_sent_to_another_store(self) -> None:
        sent: list[str] = []

        def answer(request: httpx.Request) -> httpx.Response:
            sent.append(request.url.host)
            return httpx.Response(500)

        set_shopify_client(ShopifyGraphQLClient(
            access_token="test-token", offline_mode=False, transport=httpx.MockTransport(answer)
        ))
        res = self.client.post(
            "/api/v1/live-sync/shopify/pull-catalog", json={"shop_domain": "other.myshopify.com"}
        )
        self.assertEqual(res.status_code, 422)
        self.assertIn("connect that store first", res.json()["error"])
        self.assertEqual(sent, [])

    def test_older_orders_come_only_when_lemon_knows_them(self) -> None:
        self.save_sales(
            shopify_csv=f"{SHOPIFY_HEADER}\n#11,2026-11-20 10:00:00 +0530,paid,fulfilled,Razorpay,Meera,Maharashtra,1000.00,0.00,0.00,50.00,1050.00,INR,1,Cotton Tee,1050.00,TEE-1,"
        )
        queries: list[str] = []
        nodes = [
            self._node("#11", "2026-11-20T04:30:00Z"),
            self._node("#5", "2026-09-02T04:30:00Z"),
            self._node("#21", "2026-12-03T04:30:00Z"),
        ]

        def answer(request: httpx.Request) -> httpx.Response:
            queries.append(json.loads(request.content)["variables"]["query"])
            page = {"edges": [{"node": n} for n in nodes], "pageInfo": {"hasNextPage": False, "endCursor": None}}
            return httpx.Response(200, json={"data": {"orders": page}})

        set_shopify_client(ShopifyGraphQLClient(
            access_token="test-token", offline_mode=False, transport=httpx.MockTransport(answer)
        ))
        res = self.client.post(
            "/api/v1/live-sync/sync-month",
            json={"return_period": "122026", "providers": ["shopify"]},
        )
        body = res.json().get("result") or res.json()
        self.assertEqual(body["providers"][0]["records_fetched"], 2, res.text)
        self.assertEqual(
            self.store.productivity.saved_sales_order_keys(), {"11", "21"}
        )
        self.assertIn("updated_at:>='2026-12-01", queries[0])

    def test_a_save_that_fails_changes_nothing(self) -> None:
        with patch.dict("os.environ", {"SHOPIFY_ADMIN_TOKEN": ""}), patch(
            "src.secrets.set_config_value"
        ) as write_config, patch("src.secrets.set_secret") as write_secret:
            res = self.client.post(
                "/api/v1/live-sync/credentials",
                json={"provider": "shopify", "shop_domain": "new.myshopify.com",
                      "client_id": "only-the-id"},
            )
        self.assertEqual(res.status_code, 422, res.text)
        write_config.assert_not_called()
        write_secret.assert_not_called()

    def test_a_customer_return_does_not_undo_the_cod_payout(self) -> None:
        orders = (
            "Name,Created at,Financial Status,Fulfillment Status,Payment Method,Shipping Name,"
            "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Currency,"
            "Lineitem quantity,Lineitem name,Lineitem price,Lineitem sku,Notes\n"
            "K-1,2026-12-05 10:00:00 +0530,pending,fulfilled,Cash on Delivery (COD),Diya,"
            "Maharashtra,1000.00,0.00,0.00,50.00,1050.00,INR,1,Cotton Tee,1050.00,TEE-1,\n"
        )
        head = ("Channel Order ID,AWB Code,Courier Company,Status,Payment Mode,Order Total,COD Amount,"
                "Remitted Amount,Remittance UTR,Remittance Date\n")
        sent = "K-1,AWB1,Delhivery,Delivered,COD,1050.00,1050.00,1050.00,UTR9,2026-12-15\n"
        back = "K-1,AWB2,Delhivery,RETURN DELIVERED,COD,1050.00,1050.00,0.00,,\n"
        for name, files in {
            "return last": [head + sent + back],
            "return first": [head + back + sent],
            "return next week": [head + sent, head + back],
        }.items():
            for courier in files:
                res = self.client.post(
                    "/api/v1/workspace/sales/save",
                    json={"seller_state": "MH", "shopify_csv": orders, "shiprocket_csv": courier,
                          "razorpay_csv": ""},
                )
            with self.subTest(name):
                summary = res.json()["summary"]
                self.assertEqual(summary["cod_remitted_total"], "1050.00", res.text[:400])
                self.assertEqual(summary["cod_pending_total"], "0.00")
        self.assertTrue(is_customer_return("RETURN_DELIVERED"))
        for status in ("RTO DELIVERED", "Returned to Origin", "Delivered"):
            self.assertFalse(is_customer_return(status), status)

    def test_a_login_the_provider_refuses_is_not_saved(self) -> None:
        def refuse(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "wrong"})

        client = ShiprocketClient(email="a@b.in", password="typo", offline_mode=False,
                                  transport=httpx.MockTransport(refuse))
        login = {"provider": "shiprocket", "email": "a@b.in", "password": "typo"}
        with patch.dict("os.environ", {"LEMON_OFFLINE_MODE": "0"}), patch(
            "src.api.routers.live_sync.get_shiprocket_client", return_value=client
        ), patch("src.secrets.set_config_value") as write_config, patch(
            "src.secrets.set_secret"
        ) as write_secret:
            res = self.client.post("/api/v1/live-sync/credentials", json=login)
        self.assertEqual(res.status_code, 422, res.text)
        self.assertIn("rejected your API email/password", res.json()["error"])
        self.assertIn("Nothing was saved", res.json()["error"])
        write_config.assert_not_called()
        write_secret.assert_not_called()

    def _client(self, answer) -> ShopifyGraphQLClient:  # type: ignore[no-untyped-def]
        return ShopifyGraphQLClient(
            client_id="id", client_secret="test-secret", offline_mode=False,
            transport=httpx.MockTransport(answer), sleep_fn=lambda _attempt: None,
        )

    def _month(self, scopes: list[str], start: date) -> tuple[list[dict[str, object]], str]:
        def answer(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("access_token"):
                return httpx.Response(200, json={"access_token": "t", "expires_in": 86399})
            if "accessScopes" in json.loads(request.content)["query"]:
                found = {"accessScopes": [{"handle": scope} for scope in scopes]}
                return httpx.Response(200, json={"data": {"currentAppInstallation": found}})
            page = {"edges": [{"node": self._node("#1", "2026-10-28T04:30:00Z")}],
                    "pageInfo": {"hasNextPage": False, "endCursor": None}}
            return httpx.Response(200, json={"data": {"orders": page}})

        return self._client(answer).fetch_orders(
            shop_domain="kaya.myshopify.com", start_date=start, end_date=date(2026, 12, 31)
        )

    def test_a_month_shopify_would_only_half_share_is_refused(self) -> None:
        # Today is 12 January 2027. Shopify keeps back orders older than 60 days and does not say so.
        orders, problem = self._month(["read_orders"], date(2026, 10, 1))
        self.assertEqual(orders, [])
        self.assertIn("this month would be incomplete", problem)
        self.assertEqual(self._month(["read_orders", "read_all_orders"], date(2026, 10, 1))[1], "")
        self.assertEqual(self._month([], date(2026, 12, 1))[1], "")

    def test_a_tax_fix_is_sent_again_when_shopify_is_busy(self) -> None:
        busy = {"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]}
        answers = [
            httpx.Response(401), httpx.Response(429), httpx.Response(200, json=busy),
            httpx.Response(200, json={"data": {"inventoryItemUpdate": {"userErrors": []}}}),
        ]
        sent: list[str] = []

        def answer(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("access_token"):
                return httpx.Response(200, json={"access_token": "new", "expires_in": 86399})
            sent.append(request.headers["X-Shopify-Access-Token"])
            return answers.pop(0)

        shop = self._client(answer)
        with httpx.Client(transport=httpx.MockTransport(answer)) as client:
            headers = {"X-Shopify-Access-Token": "old"}
            res = shop._post_change(client, "https://kaya.myshopify.com/x", headers, {},
                                    shop_domain="kaya.myshopify.com")
        self.assertEqual(res.status_code, 200)
        self.assertNotIn("errors", res.json())
        self.assertEqual(sent, ["old", "new", "new", "new"])

    def test_shiprocket_is_asked_only_about_delivered_cod_orders(self) -> None:
        details: list[str] = []
        rows = [
            {"id": 1, "status": "DELIVERED", "payment_method": "cod"},
            {"id": 2, "status": "IN TRANSIT", "payment_method": "cod"},
            {"id": 3, "status": "DELIVERED", "payment_method": "prepaid"},
        ]

        def answer(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path.endswith("/auth/login"):
                return httpx.Response(200, json={"token": "t"})
            if "/orders/show/" in path:
                details.append(path.rsplit("/", 1)[-1])
                if len(details) == 1:
                    return httpx.Response(429)
                return httpx.Response(200, json={"data": {"remittance_utr": "UTR7"}})
            return httpx.Response(200, json={"data": rows, "meta": {"pagination": {"total_pages": 1}}})

        client = ShiprocketClient(
            email="a@b.in", password="test-pass", offline_mode=False,
            transport=httpx.MockTransport(answer), sleep_fn=lambda _attempt: None,
        )
        body, problem = client.fetch_orders(start_date=date(2026, 12, 1), end_date=date(2026, 12, 31))
        self.assertEqual(problem, "")
        self.assertEqual(details, ["1", "1"])
        self.assertEqual(body["data"][0]["remittance_utr"], "UTR7")

    def test_a_payment_receipt_can_be_an_object_or_text(self) -> None:
        for receipt in ({"payment_id": "pay_9"}, json.dumps({"payment_id": "pay_9"})):
            with self.subTest(kind=type(receipt).__name__):
                node = self._node("#1", "2026-12-03T04:30:00Z")
                node["transactions"] = [{"id": "gid://shopify/T/1", "receiptJson": receipt}]
                order = parse_shopify_graphql_orders([node])[0]
                self.assertIn("pay_9", order.payment_references)
                self.assertEqual(order.total, Decimal("1050.00"))


if __name__ == "__main__":
    unittest.main()
