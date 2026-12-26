"""Home shows only figures that stay true after the founder acts on them."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

from checks.fixed_day import today_is
from src.api.main import set_workspace_store
from src.db.sample_company import SAMPLE_FX_RATE
from tests.test_interactive_features import _client_in

DASHBOARD = "/api/v1/workspace/monthly-dashboard?return_period=122026"
GST_QUESTION = "How much GST do I owe for December 2026?"


class TestHomeFigures(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._day = today_is(date(2026, 12, 24))
        self._day.__enter__()
        self.store, self.client = _client_in(self._tmp.name)
        self.assertEqual(self.client.post("/api/v1/workspace/seed-sample").status_code, 200)

    def tearDown(self) -> None:
        set_workspace_store(None)
        self._day.__exit__(None, None, None)
        self._tmp.cleanup()

    def dashboard(self) -> dict[str, object]:
        return self.client.get(DASHBOARD).json()

    def ask(self, question: str) -> str:
        return self.client.post("/api/v1/founder/assist", json={"question": question}).json()["reply"]

    def foreign_bill(self) -> dict[str, object]:
        state = self.client.get("/api/v1/workspace/state").json()
        return next(b for b in state["pending_bills"] if b["draft"]["currency"] == "USD")

    def test_due_date_and_days_left(self) -> None:
        body = self.dashboard()
        self.assertEqual(body["gst_due_date"], "2027-01-20")
        self.assertEqual(body["gst_days_left"], 27)

    def test_gst_promised_on_home_is_what_the_confirmed_bill_adds(self) -> None:
        before = self.dashboard()["current_metrics"]
        self.assertEqual(before["cash_gst_due_inr"], "0.00")
        self.assertEqual(before["cash_gst_waiting_inr"], "596.70")
        self.assertIn("Not counted yet: ₹596.70 GST", self.ask(GST_QUESTION).replace("Rs ", "₹"))

        bill_id = self.foreign_bill()["bill_id"]
        approved = self.client.post(
            f"/api/v1/workspace/bills/{bill_id}/approve", json={"founder_approved": True}
        )
        self.assertEqual(approved.status_code, 200)

        after = self.dashboard()["current_metrics"]
        self.assertEqual(after["cash_gst_due_inr"], "596.70")
        self.assertEqual(after["cash_gst_waiting_inr"], "0.00")
        self.assertNotIn("Not counted yet", self.ask(GST_QUESTION))

    def test_credit_on_hold_says_how_much_waits_for_a_supplier(self) -> None:
        body = self.dashboard()["current_metrics"]
        state = self.client.get("/api/v1/workspace/state?return_period=122026").json()
        nudges = state["latest_gstr2b_recon"]["whatsapp_nudges"]
        self.assertEqual(body["credit_at_risk_inr"], "2096.70")
        self.assertEqual(body["credit_with_suppliers_inr"], "900.00")
        self.assertEqual([n["stuck_itc"] for n in nudges], ["900.00"])

    def test_sample_bill_keeps_its_own_made_up_rate(self) -> None:
        draft = self.foreign_bill()["draft"]
        self.assertEqual(draft["fx_rate"], "85.0000")
        self.assertEqual(draft["fx_rate_source"], SAMPLE_FX_RATE)


class TestHomeWithoutGstNumber(unittest.TestCase):
    def test_no_due_date_for_a_business_without_a_gst_number(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, client = _client_in(tmp)
            try:
                client.post(
                    "/api/v1/workspace/profile",
                    json={"brand_name": "New Brand", "brand_gstin": "", "brand_state": "MH"},
                )
                body = client.get(DASHBOARD).json()
            finally:
                set_workspace_store(None)
        self.assertIsNone(body["gst_due_date"])
        self.assertIsNone(body["gst_days_left"])

    def test_no_money_figure_is_guessed_before_sales_are_added(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, client = _client_in(tmp)
            try:
                metrics = client.get(DASHBOARD).json()["current_metrics"]
            finally:
                set_workspace_store(None)
        self.assertFalse(metrics["has_sales_data"])
        home = (Path(__file__).parents[1] / "frontend/src/pages/HomePage.tsx").read_text("utf-8")
        self.assertIn("isCodKnown ? formatInr(metrics.stuck_cod_inr) : 'Not known yet'", home)
        self.assertIn("isGstKnown ? formatInr(metrics.cash_gst_due_inr) : 'Not known yet'", home)


if __name__ == "__main__":
    unittest.main()
