"""Sprint tests: To-Do shows the open problems of every month, without a flood of cards."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.inbox_sales import month_range_label
from tests.ship_builders import (
    payment,
    razorpay_csv,
    shipment,
    shiprocket_csv,
    shopify_csv,
    shopify_order,
)
from tests.test_ship_return_rules import _gstr2b_json, _mk_gstin

BRAND_GSTIN = "27AABCL1234C1Z4"
INVALID_BUYER_GSTIN = "29AABCF1234C1Z9"
VENDOR_GSTIN = _mk_gstin("27", "AABCF1234C")
ZERO = Decimal("0.00")


setUpModule = hold_december_2026


class _TodoMonthsCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = WorkspaceStore(Path(self._tmp.name) / "todo_months.db")
        set_workspace_store(self.store)
        self._today_patch = patch(
            "src.db.gstr2b_check.default_today_ist",
            return_value=date(2026, 12, 23),
        )
        self._today_patch.start()
        self.client = TestClient(app)
        token_resp = self.client.get("/api/v1/security/csrf")
        self.assertEqual(token_resp.status_code, 200)
        self.headers = {"X-Lemon-CSRF": token_resp.json()["csrf_token"]}
        resp = self.client.post(
            "/api/v1/workspace/profile",
            headers=self.headers,
            json={
                "brand_name": "Audit Brand",
                "brand_state": "MH",
                "brand_gstin": BRAND_GSTIN,
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._today_patch.stop()
        self._tmp.cleanup()

    def _save_sales(
        self,
        rows: list[dict[str, str]],
        ship_rows: list[dict[str, str]] | None = None,
        rzp_rows: list[dict[str, str]] | None = None,
    ):
        return self.client.post(
            "/api/v1/workspace/sales/save",
            headers=self.headers,
            json={
                "seller_state": "MH",
                "shopify_csv": shopify_csv(rows),
                "shiprocket_csv": shiprocket_csv(ship_rows or []) if ship_rows else "",
                "razorpay_csv": razorpay_csv(rzp_rows) if rzp_rows else "",
                "recon_date": "2026-12-31",
                "return_period": "122026",
            },
        )

    def _save_month(self, order_id: str, day: str, *, state: str = "MH"):
        rows = shopify_order(order_id, day, "1050.00", "50.00", state=state)
        saved = self._save_sales(
            rows,
            [shipment(order_id, "1050.00")],
            [payment(order_id, "1050.00")],
        )
        self.assertIn(saved.status_code, (200, 422), saved.text)
        return saved

    def _inbox(self, **params: str) -> dict:
        resp = self.client.get(
            "/api/v1/founder/inbox", headers=self.headers, params=params
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def _sales_ids(self, inbox: dict) -> list[str]:
        return [item["id"] for item in inbox["items"] if item["id"].startswith("sales-")]

    def _save_bill(
        self,
        *,
        bill_id: str = "CM-1",
        vendor_name: str = "Cotton Mill",
        vendor_gstin: str = VENDOR_GSTIN,
        invoice_no: str = "CM-1",
        invoice_date: str | None = "2026-11-05",
        taxable: str = "20000.00",
        cgst: str = "1800.00",
        sgst: str = "1800.00",
        total: str = "23600.00",
        return_period: str = "112026",
    ):
        resp = self.client.post(
            "/api/v1/workspace/bills/save",
            headers=self.headers,
            json={
                "draft": {
                    "bill_id": bill_id,
                    "source": "pdf_digital",
                    "vendor_name": vendor_name,
                    "vendor_gstin": vendor_gstin,
                    "invoice_no": invoice_no,
                    "invoice_date": invoice_date,
                    "hsn_or_sac": "610910",
                    "description": "Cotton fabric",
                    "taxable_value": taxable,
                    "cgst": cgst,
                    "sgst": sgst,
                    "igst": "0.00",
                    "total_amount": total,
                    "confidence": "0.98",
                    "founder_approved": True,
                },
                "booking_date": invoice_date or "2026-11-05",
                "return_period": return_period,
            },
        )
        self.assertEqual(resp.status_code, 200 if invoice_date else 422, resp.text)
        return resp

    def _save_gstr2b(self, entries: list[dict[str, str]], *, period: str):
        resp = self.client.post(
            "/api/v1/workspace/gstr2b/save",
            headers=self.headers,
            json={
                "brand_state": "MH",
                "brand_gstin": BRAND_GSTIN,
                "gstr2b_json": _gstr2b_json(entries, period=period),
            },
        )
        self.assertIn(resp.status_code, (200, 422), resp.text)
        return resp

    def _cm1_entry(self) -> dict[str, str]:
        return {
            "ctin": VENDOR_GSTIN,
            "trdnm": "Cotton Mill",
            "inum": "CM-1",
            "dt": "05-11-2026",
            "txval": "20000.00",
            "cgst": "1800.00",
            "sgst": "1800.00",
        }

    # 1
    def test_01_nine_months_of_missing_states_make_nine_cards(self) -> None:
        rows: list[dict[str, str]] = []
        ship_rows: list[dict[str, str]] = []
        rzp_rows: list[dict[str, str]] = []
        for number, month in enumerate(range(4, 13), start=4):
            order_id = f"#{number}"
            rows += shopify_order(
                order_id, f"2026-{month:02d}-05", "1050.00", "50.00", state=""
            )
            ship_rows.append(shipment(order_id, "1050.00"))
            rzp_rows.append(payment(order_id, "1050.00"))
        saved = self._save_sales(rows, ship_rows, rzp_rows)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        inbox = self._inbox()
        self.assertEqual(
            sorted(self._sales_ids(inbox)),
            sorted(f"sales-state-{month:02d}2026" for month in range(4, 13)),
        )

    # 2
    def test_02_wrong_customer_number_in_october_still_has_its_card(self) -> None:
        rows = shopify_order(
            "#10-1",
            "2026-10-05",
            "1050.00",
            "50.00",
            state="MH",
            Notes=f"GSTIN: {INVALID_BUYER_GSTIN}",
        )
        rows += shopify_order("#11-1", "2026-11-05", "1050.00", "50.00", state="MH")
        rows += shopify_order("#12-1", "2026-12-05", "1050.00", "50.00", state="MH")
        ship_rows = [
            shipment("#10-1", "1050.00"),
            shipment("#11-1", "1050.00"),
            shipment("#12-1", "1050.00"),
        ]
        rzp_rows = [
            payment("#10-1", "1050.00"),
            payment("#11-1", "1050.00"),
            payment("#12-1", "1050.00"),
        ]
        saved = self._save_sales(rows, ship_rows, rzp_rows)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        inbox = self._inbox()
        self.assertEqual(self._sales_ids(inbox), ["sales-customer_gstin-102026"])

    # 3
    def test_03_three_months_of_payouts_and_courier_records_make_one_card_each(self) -> None:
        rows: list[dict[str, str]] = []
        for month in (10, 11, 12):
            for number in (1, 2):
                order_id = f"#M{month}-{number}"
                rows += shopify_order(
                    order_id, f"2026-{month:02d}-0{number + 3}", "1050.00", "50.00", state="MH"
                )
        saved = self._save_sales(rows)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        inbox = self._inbox()
        self.assertEqual(
            sorted(self._sales_ids(inbox)),
            ["sales-order_missing_shipment-122026", "sales-payouts-122026"],
        )
        payouts = next(
            item for item in inbox["items"] if item["id"] == "sales-payouts-122026"
        )
        self.assertEqual(
            payouts["title"],
            "6 paid orders have not reached your bank yet (October to December 2026)",
        )
        self.assertEqual(payouts["action_payload"]["count"], 6)
        self.assertEqual(payouts["action_payload"]["amount"], "6300.00")
        self.assertEqual(
            payouts["action_payload"]["return_periods"], ["122026", "112026", "102026"]
        )
        self.assertEqual(payouts["action_label"], "Open December 2026")
        courier = next(
            item
            for item in inbox["items"]
            if item["id"] == "sales-order_missing_shipment-122026"
        )
        self.assertEqual(
            courier["title"],
            "6 orders have no courier record (October to December 2026)",
        )
        self.assertEqual(courier["action_payload"]["count"], 6)
        self.assertEqual(courier["action_payload"]["amount"], "6300.00")
        self.assertEqual(
            courier["action_payload"]["return_periods"], ["122026", "112026", "102026"]
        )
        self.assertEqual(courier["action_label"], "Open December 2026")

    # 4
    def test_04_cod_pending_in_two_months_is_one_card_with_the_sum(self) -> None:
        rows = shopify_order(
            "#COD-11",
            "2026-11-05",
            "1050.00",
            "50.00",
            state="MH",
            method="Cash on Delivery",
        )
        rows += shopify_order(
            "#COD-12",
            "2026-12-05",
            "1050.00",
            "50.00",
            state="MH",
            method="Cash on Delivery",
        )
        ship_rows = [
            shipment("#COD-11", "1050.00", mode="COD", cod="1050.00"),
            shipment("#COD-12", "1050.00", mode="COD", cod="1050.00"),
        ]
        saved = self._save_sales(rows, ship_rows)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        inbox = self._inbox()
        cod_cards = [
            item for item in inbox["items"] if item["id"].startswith("sales-cod-pending-")
        ]
        self.assertEqual(len(cod_cards), 1)
        card = cod_cards[0]
        self.assertEqual(card["id"], "sales-cod-pending-122026")
        self.assertEqual(
            card["title"],
            "Shiprocket COD cash not yet paid to your bank (November to December 2026)",
        )
        self.assertEqual(card["rupee_impact"], "2100.00")
        self.assertEqual(card["action_payload"]["return_periods"], ["122026", "112026"])
        self.assertEqual(card["action_label"], "Open December 2026")

    # 5
    def test_05_only_december_affected_matches_the_single_month_card(self) -> None:
        rows: list[dict[str, str]] = []
        ship_rows: list[dict[str, str]] = []
        for idx in range(40):
            order_id = f"#{1000 + idx}"
            rows += shopify_order(order_id, "2026-12-05", "1050.00", "50.00", state="MH")
            ship_rows.append(shipment(order_id, "1050.00"))
        saved = self._save_sales(rows, ship_rows)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        inbox = self._inbox()
        self.assertEqual(self._sales_ids(inbox), ["sales-payouts-122026"])
        card = next(
            item for item in inbox["items"] if item["id"] == "sales-payouts-122026"
        )
        self.assertEqual(card["title"], "40 paid orders have not reached your bank yet")
        self.assertEqual(card["action_kind"], "review_cod")
        self.assertEqual(card["action_label"], "Open this month")
        payload = card["action_payload"]
        self.assertEqual(payload["count"], 40)
        self.assertEqual(len(payload["order_ids"]), 40)
        self.assertEqual(payload["order_ids"], sorted(payload["order_ids"]))
        self.assertEqual(payload["amount"], "42000.00")
        self.assertEqual(payload["return_period"], "122026")
        self.assertEqual(payload["return_periods"], ["122026"])
        self.assertEqual(card["rupee_impact"], "42000.00")
        self.assertIn("This does not change your GST.", card["plain_reason"])
        self.assertTrue(
            card["plain_reason"].rstrip().endswith("This does not change your GST.")
        )
        self.assertEqual(Decimal(inbox["snapshot"]["money_at_risk_inr"]), Decimal("42000.00"))

    # 6
    def test_06_shop_setting_cards_come_only_from_the_newest_month_with_sales(
        self,
    ) -> None:
        # A shipping charge without GST on it makes Lemon add the GST to the return.
        october = shopify_order(
            "#SHIP-10",
            "2026-10-05",
            "1155.00",
            "50.00",
            state="MH",
            lines=[("Cotton Tee", "1050.00", "TEE-1", 1)],
            shipping="105.00",
        )
        december_clean = shopify_order(
            "#CLEAN-12", "2026-12-05", "1050.00", "50.00", state="MH"
        )
        ship_rows = [
            shipment("#SHIP-10", "1155.00"),
            shipment("#CLEAN-12", "1050.00"),
        ]
        rzp_rows = [
            payment("#SHIP-10", "1155.00"),
            payment("#CLEAN-12", "1050.00"),
        ]
        saved = self._save_sales(october + december_clean, ship_rows, rzp_rows)
        self.assertIn(saved.status_code, (200, 422), saved.text)
        inbox = self._inbox()
        self.assertNotIn(
            "SHIPPING_WITHOUT_GST",
            {
                item["action_payload"].get("code")
                for item in inbox["items"]
                if item["id"].startswith("sales-")
            },
        )
        self.assertEqual(Decimal(inbox["snapshot"]["money_at_risk_inr"]), ZERO)

        december_shipping = shopify_order(
            "#SHIP-12",
            "2026-12-06",
            "1155.00",
            "50.00",
            state="MH",
            lines=[("Cotton Tee", "1050.00", "TEE-1", 1)],
            shipping="105.00",
        )
        saved2 = self._save_sales(
            december_shipping,
            [shipment("#SHIP-12", "1155.00")],
            [payment("#SHIP-12", "1155.00")],
        )
        self.assertIn(saved2.status_code, (200, 422), saved2.text)
        inbox2 = self._inbox()
        cards = [
            item
            for item in inbox2["items"]
            if item["action_payload"].get("code") == "SHIPPING_WITHOUT_GST"
        ]
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["id"], "sales-shipping_without_gst-122026")
        self.assertEqual(cards[0]["action_payload"]["return_periods"], ["122026"])
        self.assertEqual(Decimal(inbox2["snapshot"]["money_at_risk_inr"]), Decimal("5.00"))

    # 7
    def test_07_late_reminder_names_the_bill_date_and_keeps_its_money_at_risk(
        self,
    ) -> None:
        self._save_bill()
        self._save_gstr2b([], period="112026")
        self._save_gstr2b([], period="122026")
        inbox = self._inbox()
        nudges = [item for item in inbox["items"] if item["id"].startswith("nudge-")]
        self.assertEqual(len(nudges), 1)
        card = nudges[0]
        self.assertEqual(card["id"], "nudge-1-CM-1")
        self.assertEqual(card["title"], "Cotton Mill hasn't uploaded your bill")
        self.assertEqual(
            card["plain_reason"],
            "Your supplier hasn't reported invoice CM-1 of 5 Nov 2026 to the GST portal "
            "yet. Send them a quick WhatsApp message so you don't lose ₹3,600.",
        )
        self.assertEqual(Decimal(inbox["snapshot"]["money_at_risk_inr"]), Decimal("3600.00"))

    # 8
    def test_08_december_file_with_the_invoice_replaces_the_reminder_with_one_late_card(
        self,
    ) -> None:
        self._save_bill()
        self._save_gstr2b([], period="112026")
        self._save_gstr2b([self._cm1_entry()], period="122026")
        inbox = self._inbox()
        self.assertEqual(
            [item for item in inbox["items"] if item["id"].startswith("nudge-")], []
        )
        late = [
            item for item in inbox["items"] if item["id"].startswith("late-credit-")
        ]
        self.assertEqual(len(late), 1)
        self.assertEqual(late[0]["id"], "late-credit-CM-1-122026")
        self.assertEqual(Decimal(late[0]["rupee_impact"]), Decimal("3600.00"))
        self.assertLessEqual(
            Decimal(inbox["snapshot"]["money_at_risk_inr"]), Decimal("3600.00")
        )

    # 9
    def test_09_deleted_bill_leaves_no_reminder(self) -> None:
        self._save_bill()
        self._save_gstr2b([], period="112026")
        self._save_gstr2b([], period="122026")
        before = self._inbox()
        self.assertEqual(
            len([item for item in before["items"] if item["id"].startswith("nudge-")]), 1
        )
        deleted = self.client.delete(
            "/api/v1/workspace/bills/CM-1", headers=self.headers
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        after = self._inbox()
        self.assertEqual(
            [item for item in after["items"] if item["id"].startswith("nudge-")], []
        )
        self.assertEqual(
            [item for item in after["items"] if item["id"].startswith("late-credit-")],
            [],
        )

    # 10
    def test_10_reminder_is_gone_after_the_sec_16_4_deadline(self) -> None:
        self._save_bill()
        self._save_gstr2b([], period="112026")
        alive = self.store.list_gstr2b_months(today=date(2027, 11, 30))
        self.assertEqual(len(alive), 1)
        self.assertEqual(len(alive[0].whatsapp_nudges), 1)
        self.assertEqual(alive[0].at_risk_itc_missing_or_mismatch, Decimal("3600.00"))
        expired = self.store.list_gstr2b_months(today=date(2027, 12, 1))
        self.assertEqual(len(expired), 1)
        self.assertEqual(expired[0].whatsapp_nudges, ())
        self.assertEqual(expired[0].at_risk_itc_missing_or_mismatch, ZERO)

    # 11
    def test_11_selected_return_period_shows_only_that_months_cards_and_reminder(
        self,
    ) -> None:
        for order_id, day in (
            ("#OCT-1", "2026-10-05"),
            ("#NOV-1", "2026-11-05"),
            ("#DEC-1", "2026-12-05"),
        ):
            self._save_month(order_id, day, state="")
        self._save_bill()
        self._save_gstr2b([], period="112026")
        self._save_gstr2b([], period="122026")
        inbox = self._inbox(return_period="112026")
        ids = [
            item["id"]
            for item in inbox["items"]
            if item["id"].startswith(("sales-", "nudge-", "late-credit-"))
        ]
        self.assertEqual(ids, ["sales-state-112026", "nudge-1-CM-1"])

    # 12
    def test_12_second_company_sees_none_of_the_first_companys_cards(self) -> None:
        self._save_month("#DEC-1", "2026-12-05", state="")
        self._save_bill()
        self._save_gstr2b([], period="112026")
        def card_ids(inbox: dict) -> set[str]:
            return {
                item["id"]
                for item in inbox["items"]
                if item["id"].startswith(
                    ("sales-", "nudge-", "late-credit-", "bill-", "marketplace-")
                )
            }

        first = self._inbox()
        first_ids = card_ids(first)
        self.assertIn("sales-state-122026", first_ids)
        self.assertIn("nudge-1-CM-1", first_ids)

        created = self.client.post(
            "/api/v1/workspace/companies",
            headers=self.headers,
            json={
                "company_id": "second-co",
                "brand_name": "Second Company",
                "gstin": BRAND_GSTIN,
                "state_code": "MH",
            },
        )
        self.assertEqual(created.status_code, 200, created.text)
        activated = self.client.post(
            "/api/v1/workspace/companies/second-co/activate", headers=self.headers
        )
        self.assertEqual(activated.status_code, 200, activated.text)
        second = self._inbox()
        second_ids = card_ids(second)
        self.assertFalse(
            first_ids & second_ids, f"First company cards leaked: {first_ids & second_ids}"
        )
        self.assertEqual(second_ids, set())
        self.assertEqual(Decimal(second["snapshot"]["money_at_risk_inr"]), ZERO)

    # 13
    def test_13_month_range_labels_and_sales_month_limit(self) -> None:
        self.assertEqual(month_range_label(["122026"]), "December 2026")
        self.assertEqual(
            month_range_label(["102026", "112026", "122026"]),
            "October to December 2026",
        )
        self.assertEqual(
            month_range_label(["112026", "122026", "012027"]),
            "November 2026 to January 2027",
        )
        self.assertEqual(
            month_range_label(["122026", "102026"]), "October to December 2026"
        )
        self._save_month("#OCT-13", "2026-10-05")
        self._save_month("#NOV-13", "2026-11-05")
        self._save_month("#DEC-13", "2026-12-05")
        self.assertEqual(
            [month.return_period for month in self.store.list_sales_months()],
            ["122026", "112026", "102026"],
        )
        self.assertEqual(
            [month.return_period for month in self.store.list_sales_months(limit=1)],
            ["122026"],
        )
        self.assertEqual(
            [
                month.return_period
                for month in self.store.list_sales_months(limit=1, selected="102026")
            ],
            ["122026", "102026"],
        )
        self.assertEqual(
            [
                month.return_period
                for month in self.store.list_sales_months(limit=1, selected="112026")
            ],
            ["122026", "112026"],
        )

    # 14
    def test_14_a_bill_without_a_date_counts_once_not_once_per_month(self) -> None:
        self._save_bill(bill_id="CM-0", invoice_no="CM-0", invoice_date=None)
        self._save_bill()
        for period in ("102026", "112026", "122026"):
            self._save_gstr2b([], period=period)
        inbox = self._inbox()
        self.assertEqual(
            [item["id"] for item in inbox["items"] if item["id"].startswith("nudge-")],
            ["nudge-1-CM-1"],
        )
        # 3,600 for the reminder of CM-1 and 3,600 for CM-0, which waits for its date.
        self.assertEqual(Decimal(inbox["snapshot"]["money_at_risk_inr"]), Decimal("7200.00"))

    # 15
    def test_15_chat_names_the_reminder_of_an_older_month(self) -> None:
        self._save_bill()
        self._save_gstr2b([], period="112026")
        self._save_gstr2b([], period="122026")
        resp = self.client.post(
            "/api/v1/chat/ask",
            headers=self.headers,
            json={"question": "Which suppliers are holding up my GST credit?"},
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        answer = resp.json()["assistant_message"]["content"]
        self.assertIn("Cotton Mill (Invoice CM-1 of 5 Nov 2026)", answer)
        self.assertIn("3,600", answer)
        self.assertNotIn("No registered supplier", answer)


if __name__ == "__main__":
    unittest.main()
