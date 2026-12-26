"""What the founder corrects, "Is this bill right?", and the score that comes out."""

from __future__ import annotations

import tempfile
import unittest
from collections.abc import Iterable
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from src.api.deps import set_workspace_store
from src.api.main import app
from src.db.store import WorkspaceStore
from src.engine.reading_record import (
    AMOUNTS,
    DATE,
    GST_NUMBER,
    NUMBER,
    SUPPLIER,
    corrected_details,
    reading_record,
)
from src.schema import (
    BrandProfileUpdateRequest,
    PurchaseBillDraft,
    PurchaseBillSource,
    SafeEndState,
    StoredPurchaseBill,
)
from tests.test_supplier_numbers import NAME, OWN, RIGHT, bill

LAST_WEEK = date(2026, 12, 16)  # a Wednesday
THIS_WEEK = date(2026, 12, 21)  # the Monday after it


class TestWhatCountsAsACorrection(unittest.TestCase):
    def corrected(self, before: PurchaseBillDraft, **changed: Any) -> dict[str, str]:
        return corrected_details(before, before.model_copy(update=changed))

    def test_every_detail_that_is_read(self) -> None:
        for detail, changed, had in (
            (DATE, {"invoice_date": date(2026, 12, 11)}, "2026-12-10"),
            (NUMBER, {"invoice_no": "12"}, "1"),
            (SUPPLIER, {"vendor_name": "Nakoda Labels"}, NAME),
            (GST_NUMBER, {"vendor_gstin": ""}, RIGHT),
            (AMOUNTS, {"taxable_value": Decimal("1001.00")}, None),
            (AMOUNTS, {"total_amount": Decimal("1181.00")}, None),
        ):
            with self.subTest(detail):
                found = self.corrected(bill("1"), **changed)
                self.assertEqual(list(found), [detail])
                if had is not None:
                    self.assertEqual(found[detail], had)

    def test_the_same_value_written_differently_is_none(self) -> None:
        saved = bill("SG 1", vendor_name="Nakoda Labels Pvt Ltd")
        for changed in (
            {"invoice_no": "sg1"},
            {"vendor_name": "NAKODA LABELS"},
            {"vendor_gstin": RIGHT.lower()},
            {"total_amount": Decimal("1180")},
        ):
            with self.subTest(changed):
                self.assertEqual(self.corrected(saved, **changed), {})

    def test_what_a_bill_is_for_is_no_reading(self) -> None:
        self.assertEqual(self.corrected(bill("1"), claim_credit=False, hsn_or_sac="4819"), {})

    def test_the_rate_of_a_foreign_bill_is_no_reading(self) -> None:
        dollars = bill("1", currency="USD", usd_amount=Decimal("20.00"))
        rate = {"fx_rate": Decimal("90"), "total_amount": Decimal("1800.00")}
        self.assertEqual(self.corrected(dollars, **rate), {})
        self.assertEqual(list(self.corrected(dollars, usd_amount=Decimal("200"))), [AMOUNTS])

    def test_the_first_reading_is_kept_and_typing_it_back_undoes_it(self) -> None:
        first = bill("1")
        second = first.model_copy(update={"invoice_no": "7"})
        second = second.model_copy(update={"corrected": corrected_details(first, second)})
        self.assertEqual(self.corrected(second, invoice_no="8"), {NUMBER: "1"})
        self.assertEqual(self.corrected(second, invoice_no="1"), {})

    def test_a_bill_that_lemon_did_not_read(self) -> None:
        typed = bill("1", source=PurchaseBillSource.MANUAL_ENTRY)
        unreadable = bill("1", "", extractor_mode="gemini_error_fallback")
        for draft in (typed, unreadable):
            self.assertEqual(self.corrected(draft, invoice_no="9"), {})
            self.assertEqual(reading_record([draft]).bills_read, 0)


class TestInTheBooks(unittest.TestCase):
    """Through the saved books and the addresses the page uses."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with today_is(LAST_WEEK):
            self.store = WorkspaceStore(Path(folder.name) / "books.db")
            self.store.update_brand_profile(
                BrandProfileUpdateRequest(brand_name="Kaya Glow", brand_state="MH", brand_gstin=OWN)
            )
        set_workspace_store(self.store)
        self.addCleanup(set_workspace_store, None)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.client.headers["X-Lemon-CSRF"] = token

    def add(self, numbers: Iterable[int], day: date = LAST_WEEK, **changed: Any) -> None:
        with today_is(day):
            drafts = [bill(str(number), **changed) for number in numbers]
            self.store.bills.save_purchase_bills(drafts, booking_date=day)
            for draft in drafts:
                self.store.save_bill_document(
                    draft.bill_id, filename="b.png", mime_type="image/png", file_bytes=b"picture"
                )

    def question(self, day: date = THIS_WEEK) -> dict[str, Any] | None:
        with today_is(day):
            items = self.client.get("/api/v1/founder/inbox").json()["items"]
        found = [item for item in items if item["id"].startswith("bill-compare-")]
        self.assertLessEqual(len(found), 1)
        return found[0] if found else None

    def answer(self, card: dict[str, Any], day: date = THIS_WEEK, **body: Any) -> int:
        address = f"/api/v1/workspace/bills/{card['action_payload']['bill_id']}/approve"
        with today_is(day):
            # The page always sends that you approve. This answer does not say so.
            sent = {"founder_approved": True, "compared": "yes", **body}
            return self.client.post(address, json=sent).status_code

    def saved(self, bill_id: str) -> StoredPurchaseBill:
        state = self.store.get_workspace_state()
        return next(b for b in (*state.verified_bills, *state.pending_bills) if b.bill_id == bill_id)

    def record(self) -> dict[str, Any]:
        return dict(self.client.get("/api/v1/workspace/reading-record").json())

    def test_a_correction_is_counted_once_by_its_kind(self) -> None:
        self.add(range(3))
        for body in ({"invoice_no": "77"}, {"invoice_no": "78"}, {"invoice_date": "2026-12-11"}):
            answer = self.client.post("/api/v1/workspace/bills/BILL-1/approve", json=body)
            self.assertEqual(answer.status_code, 200)
        self.client.post("/api/v1/workspace/bills/BILL-2/approve", json={"claim_credit": False})
        self.assertEqual(self.saved("BILL-1").draft.corrected, {NUMBER: "1", DATE: "2026-12-10"})
        record = self.record()
        self.assertEqual((record["bills_read"], record["bills_corrected"]), (3, 1))
        self.assertEqual(record["corrected"], {NUMBER: 1, DATE: 1})
        self.assertEqual(record["bills_compared"], 0)  # nobody asked, so it says nothing here

    def test_the_number_that_lemon_put_right_is_no_correction(self) -> None:
        self.add([1])
        self.add([2], gstin=RIGHT[:7] + "4" + RIGHT[8:])
        self.client.post("/api/v1/workspace/bills/BILL-2/approve", json={"vendor_gstin": RIGHT})
        self.assertEqual(self.record()["bills_corrected"], 0)

    def test_one_question_a_week_and_one_bill_in_ten(self) -> None:
        self.add(range(9))
        self.assertIsNone(self.question(), "nine bills are too few")
        self.add([9])
        self.assertIsNone(self.question(LAST_WEEK), "these bills came in this week")
        card = self.question()
        assert card is not None
        self.assertEqual(self.question(THIS_WEEK + timedelta(days=6)), card)
        self.assertEqual(self.answer(card), 200)
        self.assertIsNone(self.question())
        next_week = THIS_WEEK + timedelta(days=7)
        self.assertIsNone(self.question(next_week), "ten bills give one question")
        self.add(range(10, 20))
        other = self.question(next_week)
        assert other is not None
        self.assertNotEqual(other["id"], card["id"])

    def test_one_answer_is_enough_for_the_week(self) -> None:
        self.add(range(40))
        card = self.question()
        assert card is not None
        self.assertEqual(self.answer(card), 200)
        self.assertIsNone(self.question(THIS_WEEK + timedelta(days=6)))
        self.assertIsNotNone(self.question(THIS_WEEK + timedelta(days=7)))

    def test_bills_that_come_in_do_not_change_the_question(self) -> None:
        self.add(range(10))
        card = self.question()
        self.add(range(10, 40), day=THIS_WEEK)
        self.assertEqual(self.question(), card)

    def test_yes_it_is_right(self) -> None:
        self.add(range(10))
        card = self.question()
        assert card is not None
        self.assertEqual(self.answer(card), 200)
        kept = self.saved(card["action_payload"]["bill_id"])
        self.assertEqual((kept.draft.compared, kept.draft.compared_on), ("right", THIS_WEEK))
        self.assertFalse(kept.draft.founder_approved, "you did not say what the bill is for")
        self.assertTrue(kept.result.auto_booked_reason)
        self.assertEqual(self.store.list_vendor_memory(), [])
        record = self.record()
        self.assertEqual((record["bills_compared"], record["compared_right"]), (1, 1))
        history = self.client.get(f"/api/v1/workspace/bills/{kept.bill_id}/history").json()
        self.assertIn("it is right", history["events"][0]["detail"])

    def test_a_mistake_that_you_correct(self) -> None:
        self.add(range(10))
        card = self.question()
        assert card is not None
        self.assertEqual(self.answer(card, invoice_date="2026-12-01"), 200)
        kept = self.saved(card["action_payload"]["bill_id"])
        self.assertEqual((kept.draft.compared, kept.draft.invoice_date), ("wrong", date(2026, 12, 1)))
        record = self.record()
        self.assertEqual((record["bills_compared"], record["compared_right"]), (1, 0))
        self.assertEqual(record["corrected"], {DATE: 1})

    def test_a_correction_that_does_not_add_up_is_asked_about(self) -> None:
        self.add(range(10))
        card = self.question()
        assert card is not None
        self.assertEqual(self.answer(card, total_amount="1500.00"), 422)
        kept = self.saved(card["action_payload"]["bill_id"])
        self.assertNotEqual(kept.result.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(self.record()["compared_right"], 0)
        self.assertIsNone(self.question())

    def test_a_mistake_found_later_counts_too(self) -> None:
        self.add(range(10))
        card = self.question()
        assert card is not None
        self.answer(card)
        address = f"/api/v1/workspace/bills/{card['action_payload']['bill_id']}/approve"
        self.client.post(address, json={"invoice_no": "ZZ-1"})
        record = self.record()
        self.assertEqual((record["bills_compared"], record["compared_right"]), (1, 0))

    def test_it_waits_for_a_quiet_moment(self) -> None:
        self.add(range(10))
        card = self.question()
        assert card is not None
        with today_is(THIS_WEEK):
            inbox = self.client.get("/api/v1/founder/inbox").json()
        self.assertEqual(inbox["snapshot"]["pending_count"], 0)
        self.assertEqual(inbox["headline"], "Your books look clean")
        shown = {one["label"]: one["value"] for one in card["action_payload"]["read_details"]}
        self.assertEqual((shown["Supplier"], shown["GST number"]), (NAME, RIGHT))

    def test_skip(self) -> None:
        self.add(range(10))
        card = self.question()
        assert card is not None
        skip = card["action_payload"]["choices"][0]
        self.assertEqual((skip["label"], self.answer(card, **skip["body"])), ("Skip", 200))
        self.assertIsNone(self.question())
        self.assertEqual(self.record()["bills_compared"], 0)

    def test_which_bills_are_asked_about(self) -> None:
        self.add(range(10), day=LAST_WEEK - timedelta(days=90))
        self.assertIsNone(self.question(), "these bills are too old")
        typed = {"source": PurchaseBillSource.MANUAL_ENTRY}
        self.add(range(20, 30), **typed)
        self.assertIsNone(self.question(), "you typed these bills in yourself")
        self.add([40])
        card = self.question()
        assert card is not None
        self.assertEqual(card["action_payload"]["bill_id"], "BILL-40")

    def test_a_bill_without_its_file_is_not_asked_about(self) -> None:
        with today_is(LAST_WEEK):
            drafts = [bill(str(number)) for number in range(10)]
            self.store.bills.save_purchase_bills(drafts, booking_date=LAST_WEEK)
        self.assertIsNone(self.question())


if __name__ == "__main__":
    unittest.main()
