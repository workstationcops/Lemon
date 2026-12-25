"""Medicines and food bought to sell keep their GST credit, and only the founder says which it was.

Section 17(5) of the CGST Act blocks food for personal use and allows it for what a business sells.
Photos of genuine medicine bills showed on 25 December 2026 that Lemon blocked them. The bills stay
out of this public project. Every name and number here is invented.
"""

from __future__ import annotations

import tempfile
import unittest
from decimal import Decimal
from typing import Any

from checks.fixed_day import hold_december_2026
from src.ai.bill_decisions import (
    FOOD_LICENCE_RE,
    BillTaxClassificationDecision,
    apply_tax_classification_to_draft,
)
from src.ai.bill_extractor import _draft_from_gemini_json
from src.schema import (
    ExpenseCategory,
    PurchaseBillDraft,
    PurchaseBillResult,
    PurchaseBillSource,
    SafeEndState,
    WorkspaceBillApproveRequest,
)
from src.schemas.bills import SELL_OR_USE_QUESTION
from tests.test_autopilot import CLEAN, _Books
from tests.test_bill_tax_classifier_decisions import _run_tax, _tax_answers

setUpModule = hold_december_2026

D = Decimal
MEDICINE: dict[str, Any] = {
    "vendor_name": "Sample Pharma Distributors",
    "hsn_or_sac": "30049099",
    "description": "Sample 500 mg tablets, 40 strips",
}
ASKED = CLEAN | MEDICINE | {
    "tax_classifier_needs_review": True,
    "tax_classifier_reason": SELL_OR_USE_QUESTION,
}


def sorted_bill(
    *, sec: str, bucket: str = "manual_ca_review", prob: str = "0.60", **bill: Any
) -> BillTaxClassificationDecision:
    with tempfile.TemporaryDirectory() as folder:
        answers = _tax_answers(bucket=bucket, bucket_prob=prob, sec=sec)
        return _run_tax(folder, answers, **(MEDICINE | bill))[0]


class TestHowABillIsSorted(unittest.TestCase):
    def assertAsks(self, decision: BillTaxClassificationDecision) -> None:
        self.assertEqual(decision.reason, SELL_OR_USE_QUESTION)
        self.assertFalse(decision.sec_17_5_blocked_hint)
        self.assertIsNone(decision.category_hint)
        draft = apply_tax_classification_to_draft(PurchaseBillDraft(**(CLEAN | MEDICINE)), decision)
        self.assertTrue(draft.tax_classifier_needs_review)

    def test_a_half_suspicion_about_goods_is_a_question(self) -> None:
        for sec in ("0.35", "0.60", "0.89"):
            with self.subTest(sec=sec):
                self.assertAsks(sorted_bill(sec=sec))

    def test_unclear_medicine_and_food_get_the_same_question(self) -> None:
        for code in ("3004", "090240", "2202"):
            with self.subTest(code=code):
                self.assertAsks(sorted_bill(sec="0.10", hsn_or_sac=code))
        other = sorted_bill(sec="0.10", hsn_or_sac="6912", description="Ceramic mugs")
        self.assertNotEqual(other.reason, SELL_OR_USE_QUESTION)

    def test_clear_stock_is_not_asked_about(self) -> None:
        stock = sorted_bill(sec="0.05", bucket="raw_material_or_inventory", prob="0.93")
        self.assertEqual(stock.action, "accept")
        self.assertIs(stock.category_hint, ExpenseCategory.INVENTORY_GOODS)

    def test_what_is_surely_personal_and_services_stay_blocked(self) -> None:
        for bill in (
            {"sec": "0.95", "hsn_or_sac": "1704", "description": "Sweets for staff"},
            {"sec": "0.60", "hsn_or_sac": "999312", "description": "Health check-up of staff"},
            {"sec": "0.60", "hsn_or_sac": "", "description": "Health check-up of staff"},
            {"sec": "0.60", "hsn_or_sac": "2106", "description": "Team lunch"},
        ):
            with self.subTest(bill=bill):
                self.assertTrue(sorted_bill(**bill).sec_17_5_blocked_hint)


class TestFoodLicenceNumber(unittest.TestCase):
    def test_a_licence_number_is_not_a_meal(self) -> None:
        for printed in ("Food Lic. No. 107", "FOOD LICENCE NO 107", "Food LicNo:107",
                        "Food & Drug Lic No 107", "FOOD LLC. N 107", "Food Safety License 107"):  # fmt: skip
            with self.subTest(printed=printed):
                self.assertIsNotNone(FOOD_LICENCE_RE.search(printed))
                self.assertFalse(sorted_bill(sec="0.10", raw_text=printed).sec_17_5_blocked_hint)
                self.assertFalse(self._read(printed).sec_17_5_hint)

    def test_real_food_still_counts(self) -> None:
        for printed in ("Food and drinks for 8 guests", "Food bill", "Licensed cafe, food served"):
            with self.subTest(printed=printed):
                self.assertIsNone(FOOD_LICENCE_RE.search(printed))
                self.assertTrue(self._read(printed).sec_17_5_hint)

    @staticmethod
    def _read(printed: str) -> PurchaseBillDraft:
        return _draft_from_gemini_json(
            MEDICINE | {"document_type": "gst_purchase_invoice", "total_amount": "10500"},
            source=PurchaseBillSource.TEXT_PASTE,
            filename="bill.jpg",
            bill_id="LICENCE-1",
            ai_cost_inr=D("0"),
            raw_excerpt="",
            source_text=printed,
        )


class TestTheFoundersAnswer(_Books):
    def card(self, bill_id: str) -> dict[str, Any]:
        items = self.client.get("/api/v1/founder/inbox").json()["items"]
        return next(one for one in items if one["action_payload"].get("bill_id") == bill_id)

    def answer(self, bill_id: str, choice: int) -> PurchaseBillResult:
        body = self.card(bill_id)["action_payload"]["choices"][choice]["body"]
        saved = self.client.post(f"/api/v1/workspace/bills/{bill_id}/approve", json=body)
        return PurchaseBillResult.model_validate(saved.json()["bill"])

    def test_it_asks_with_two_answers_and_a_plain_yes_is_not_one(self) -> None:
        self.assertAsked(self.save(ASKED, bill_id="A"))
        card = self.card("A")
        self.assertEqual(card["title"], "What did you buy from Sample Pharma Distributors?")
        self.assertEqual(card["plain_reason"], SELL_OR_USE_QUESTION)
        self.assertEqual(
            [one["label"] for one in card["action_payload"]["choices"]],
            ["To sell or make products", "Own use, no GST credit"],
        )
        self.store.approve_or_update_bill("A", WorkspaceBillApproveRequest(founder_approved=True))
        self.assertEqual(self.card("A")["title"], card["title"])

    def test_bought_to_sell_claims_the_gst_and_is_asked_once(self) -> None:
        self.save(ASKED, bill_id="A")
        booked = self.answer("A", 0)
        self.assertIs(booked.safe_end_state, SafeEndState.AUTO_VERIFIED, booked.exceptions)
        self.assertIs(booked.category, ExpenseCategory.INVENTORY_GOODS)
        self.assertEqual(booked.blocked_itc, D("0.00"))
        following = self.save(ASKED, bill_id="B", invoice_no="SPD/2")
        self.assertBooked(following)
        self.assertEqual(following.blocked_itc, D("0.00"))

    def test_own_use_claims_nothing(self) -> None:
        self.save(ASKED, bill_id="A")
        booked = self.answer("A", 1)
        self.assertIs(booked.safe_end_state, SafeEndState.AUTO_VERIFIED, booked.exceptions)
        self.assertTrue(booked.sec_17_5_blocked)
        self.assertEqual(booked.blocked_itc, D("500.00"))


if __name__ == "__main__":
    unittest.main()
