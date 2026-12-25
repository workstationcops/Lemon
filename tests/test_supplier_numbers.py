"""A GST number that a photo garbled, and the same supplier's other bills."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from src.api.deps import set_workspace_store
from src.api.main import app
from src.db.bills_repo import DuplicateBillError
from src.db.store import WorkspaceStore
from src.engine.gst import compute_gstin_checksum_char
from src.engine.supplier_numbers import NOTHING_KNOWN, KnownNumber, known_number
from src.schema import (
    BrandProfileUpdateRequest,
    PurchaseBillDraft,
    PurchaseBillResult,
    PurchaseBillSource,
    SafeEndState,
    StoredPurchaseBill,
)


def gst_number(first_14: str) -> str:
    return first_14 + compute_gstin_checksum_char(first_14)


OWN = "27AABCL1234C1Z4"
NAME = "Shree Ganesh Packaging Works"
RIGHT = gst_number("27AAKFS6921G1Z")
MISREAD = RIGHT[:7] + "4" + RIGHT[8:]  # one digit
FAR_OFF = RIGHT[:7] + "4129" + RIGHT[11:]  # three digits
OTHER_STATE = gst_number("24AAKFS6921G1Z")
ANOTHER_FIRM = gst_number("27AAQFS1108K1Z")
DAY = date(2026, 12, 20)


def bill(number: str, gstin: str = RIGHT, **changed: Any) -> PurchaseBillDraft:
    values: dict[str, Any] = {
        "bill_id": f"BILL-{number}",
        "source": PurchaseBillSource.WHATSAPP_PHOTO,
        "extractor_mode": "live_datalab_fast",
        "gstin_from_photo": True,
        "details_confirmed": True,
        "confidence": Decimal("0.95"),
        "vendor_name": NAME,
        "vendor_gstin": gstin,
        "invoice_no": number,
        "invoice_date": date(2026, 12, 10),
        "hsn_or_sac": "481910",
        "description": "Corrugated mailer boxes",
        "taxable_value": Decimal("1000.00"),
        "cgst": Decimal("90.00"),
        "sgst": Decimal("90.00"),
        "total_amount": Decimal("1180.00"),
        "company_on_bill": True,
        "buyer_gstin_on_bill": True,
    }
    return PurchaseBillDraft(**{**values, **changed})


class TestTheRule(unittest.TestCase):
    """What Lemon may conclude from the numbers it knows."""

    def known(
        self, draft: PurchaseBillDraft, *suppliers: tuple[str, str], own: str = OWN
    ) -> KnownNumber:
        return known_number(draft, suppliers or ((NAME, RIGHT),), own_gstin=own)

    def test_a_small_slip_on_a_photo_is_put_right(self) -> None:
        for read in (MISREAD, RIGHT[:-1] + ("A" if RIGHT[-1] != "A" else "B"), RIGHT[:13] + "7" + RIGHT[14:]):
            with self.subTest(read=read):
                self.assertEqual(self.known(bill("1", read)), KnownNumber(RIGHT, True))

    def test_a_valid_number_is_never_touched(self) -> None:
        for read in (RIGHT, OTHER_STATE, ANOTHER_FIRM):
            with self.subTest(read=read):
                self.assertEqual(self.known(bill("1", read)), NOTHING_KNOWN)

    def test_another_branch_is_never_put_right(self) -> None:
        """The state or the registration was read differently, so it can be another number."""
        branch = OTHER_STATE[:-1] + ("A" if OTHER_STATE[-1] != "A" else "B")
        second = RIGHT[:12] + "2" + RIGHT[13:]
        for read in (branch, second):
            with self.subTest(read=read):
                self.assertFalse(self.known(bill("1", read)).is_small_slip)

    def test_anything_less_clear_is_only_offered(self) -> None:
        for draft in (
            bill("1", FAR_OFF),
            bill("1", MISREAD[:-1]),
            bill("1", RIGHT[:10]),
            bill("1", RIGHT[4:]),
            bill("1", ""),
            bill("1", MISREAD, gstin_from_photo=False),
            bill("1", MISREAD, founder_approved=True),
            bill("1", MISREAD, held_by_founder=True),
        ):
            with self.subTest(draft=draft.vendor_gstin):
                self.assertEqual(self.known(draft), KnownNumber(RIGHT, False))

    def test_a_number_that_a_digital_bill_prints_is_not_a_misreading(self) -> None:
        digital = bill("1", MISREAD, gstin_from_photo=False, extractor_mode="deterministic_text")
        self.assertEqual(self.known(digital), NOTHING_KNOWN)

    def test_bills_that_need_no_number(self) -> None:
        for draft in (
            bill("1", "", cgst=Decimal("0"), sgst=Decimal("0"), total_amount=Decimal("1000")),
            bill("1", MISREAD, claim_credit=False),
            bill("1", MISREAD, tampered=True),
            bill("1", MISREAD, currency="USD"),
            bill("1", MISREAD, vendor_name=""),
        ):
            self.assertEqual(self.known(draft), NOTHING_KNOWN)

    def test_only_the_same_supplier_counts(self) -> None:
        self.assertEqual(self.known(bill("1", MISREAD), ("Ganesh Traders", RIGHT)), NOTHING_KNOWN)
        self.assertEqual(self.known(bill("1", MISREAD), (NAME, OWN)), NOTHING_KNOWN)
        self.assertEqual(self.known(bill("1", MISREAD), (NAME, FAR_OFF)), NOTHING_KNOWN)

    def test_a_letter_lost_in_a_long_name(self) -> None:
        photo = bill("1", MISREAD, vendor_name="Shree Ganesh Packging Works")
        self.assertEqual(self.known(photo), KnownNumber(RIGHT, True))
        short = bill("1", MISREAD, vendor_name="Raj Co")
        self.assertEqual(self.known(short, ("Ram Co", RIGHT)), NOTHING_KNOWN)

    def test_another_firm_with_a_similar_name_is_never_offered(self) -> None:
        read = ANOTHER_FIRM[:7] + "9" + ANOTHER_FIRM[8:]
        alike = "Shree Ganesh Packaging Work"
        for name in (NAME, alike):
            with self.subTest(name):
                self.assertEqual(self.known(bill("1", read, vendor_name=name)), NOTHING_KNOWN)
        self.assertEqual(self.known(bill("1", "", vendor_name=alike)), NOTHING_KNOWN)
        self.assertEqual(self.known(bill("1", RIGHT[:9])), NOTHING_KNOWN)  # too little is left

    def test_two_numbers_that_could_both_be_meant(self) -> None:
        near = gst_number(RIGHT[:8] + "7" + RIGHT[9:14])
        both = ((NAME, RIGHT), (NAME, near))
        self.assertEqual(self.known(bill("1", MISREAD), *both), NOTHING_KNOWN)
        branches = ((NAME, RIGHT), (NAME, OTHER_STATE))
        self.assertEqual(self.known(bill("1", MISREAD), *branches), KnownNumber(RIGHT, True))
        torn = bill("1", RIGHT[2:])  # the two digits that tell the branches apart are missing
        self.assertEqual(self.known(torn, *branches), NOTHING_KNOWN)


class TestInTheBooks(unittest.TestCase):
    """The same through the saved books and the addresses the page uses."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        day = today_is(DAY)
        day.__enter__()
        self.addCleanup(day.__exit__, None, None, None)
        self.store = WorkspaceStore(Path(folder.name) / "books.db")
        self.store.update_brand_profile(
            BrandProfileUpdateRequest(brand_name="Kaya Glow", brand_state="MH", brand_gstin=OWN)
        )
        set_workspace_store(self.store)
        self.addCleanup(set_workspace_store, None)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.client.headers["X-Lemon-CSRF"] = token

    def save(self, *drafts: PurchaseBillDraft) -> dict[str, PurchaseBillResult | ValueError]:
        return self.store.bills.save_purchase_bills(drafts, booking_date=DAY)

    def saved(self, bill_id: str) -> StoredPurchaseBill:
        state = self.store.get_workspace_state()
        return next(
            one for one in (*state.verified_bills, *state.pending_bills) if one.bill_id == bill_id
        )

    def card(self, bill_id: str) -> dict[str, Any]:
        items = self.client.get("/api/v1/founder/inbox").json()["items"]
        return next(i for i in items if i["action_payload"].get("bill_id") == bill_id)

    def press(self, bill_id: str, body: dict[str, Any]) -> int:
        address = f"/api/v1/workspace/bills/{bill_id}/approve"
        return self.client.post(address, json=body).status_code

    def test_the_next_photo_of_a_known_supplier_is_booked(self) -> None:
        self.save(bill("1"))
        self.save(bill("2", MISREAD))
        kept = self.saved("BILL-2")
        self.assertEqual(kept.result.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual((kept.draft.vendor_gstin, kept.draft.gstin_as_read), (RIGHT, MISREAD))
        self.assertIn("was hard to read, so Lemon used", kept.result.auto_booked_reason)
        self.assertEqual(kept.result.eligible_goods_itc, Decimal("180.00"))

    def test_the_order_of_the_photos_does_not_matter(self) -> None:
        self.save(bill("1", MISREAD), bill("2"))
        self.assertEqual(self.saved("BILL-1").draft.vendor_gstin, RIGHT)
        self.save(bill("3", MISREAD, vendor_name="Nakoda Labels"))
        self.assertEqual(self.saved("BILL-3").result.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.save(bill("4", vendor_name="Nakoda Labels"))
        self.assertEqual(self.saved("BILL-3").result.safe_end_state, SafeEndState.AUTO_VERIFIED)

    def test_one_correction_helps_the_other_waiting_bills(self) -> None:
        self.save(bill("1", MISREAD), bill("2", MISREAD))
        self.assertNotIn("other bills show", self.card("BILL-1")["plain_reason"])
        self.assertEqual(self.press("BILL-1", {"vendor_gstin": RIGHT}), 200)
        self.assertEqual(self.saved("BILL-2").draft.vendor_gstin, RIGHT)
        self.assertEqual(self.saved("BILL-2").result.safe_end_state, SafeEndState.AUTO_VERIFIED)

    def test_the_known_number_is_one_tap_away(self) -> None:
        self.save(bill("1"), bill("2", FAR_OFF))
        card = self.card("BILL-2")
        self.assertIn(f"other bills show {RIGHT}", card["plain_reason"])
        first = card["action_payload"]["choices"][0]
        self.assertEqual(first["label"], f"The bill shows {RIGHT}")
        self.assertEqual(self.press("BILL-2", first["body"]), 200)
        kept = self.saved("BILL-2").draft
        self.assertEqual((kept.vendor_gstin, kept.known_gstin), (RIGHT, ""))

    def test_the_tap_answers_only_the_question_about_the_number(self) -> None:
        self.save(bill("1"), bill("2", FAR_OFF, confidence=Decimal("0.55")))
        (first, *_) = self.card("BILL-2")["action_payload"]["choices"]
        self.assertEqual(self.press("BILL-2", first["body"]), 422)
        kept = self.saved("BILL-2")
        self.assertEqual(kept.draft.vendor_gstin, RIGHT)
        self.assertEqual(kept.result.safe_end_state, SafeEndState.NEEDS_REVIEW)

    def test_one_question_at_a_time(self) -> None:
        """The date first, on its own. The number comes after it."""
        unclear = {"details_confirmed": False, "unconfirmed": {"invoice_date": ""}}
        self.save(bill("1"), bill("2", FAR_OFF, **unclear))
        card = self.card("BILL-2")
        self.assertIn("date", card["title"])
        self.assertFalse(card["action_payload"].get("choices"))
        answer = {"founder_approved": True, "invoice_date": "2026-12-10"}
        self.assertEqual(self.press("BILL-2", answer), 422)
        card = self.card("BILL-2")
        self.assertIn("GST number", card["title"])
        self.assertEqual(self.press("BILL-2", card["action_payload"]["choices"][0]["body"]), 200)

    def test_a_missing_number_is_offered_but_never_filled_in(self) -> None:
        self.save(bill("1"), bill("2", ""))
        self.assertEqual(self.saved("BILL-2").draft.vendor_gstin, "")
        self.assertIn(f"other bills show {RIGHT}", self.card("BILL-2")["plain_reason"])

    def test_a_number_the_founder_typed_stays(self) -> None:
        self.save(bill("1"), bill("2", FAR_OFF))
        self.press("BILL-2", {"vendor_gstin": MISREAD, "founder_approved": False})
        self.save(bill("3"))
        self.assertEqual(self.saved("BILL-2").draft.vendor_gstin, MISREAD)

    def test_a_second_photo_of_the_same_bill_is_still_a_copy(self) -> None:
        self.save(bill("1"))
        found = self.save(bill("1", MISREAD, bill_id="COPY"))
        self.assertIsInstance(found["COPY"], DuplicateBillError)
        together = self.save(
            bill("7", MISREAD, bill_id="A", vendor_name="Nakoda Labels"),
            bill("7", bill_id="B", vendor_name="Nakoda Labels", total_amount=Decimal("1180.00")),
        )
        self.assertEqual(len(together), 2)
        self.assertEqual(self.saved("A").result.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertEqual(self.saved("B").result.safe_end_state, SafeEndState.AUTO_VERIFIED)

    def test_only_a_supplier_in_the_books_is_known(self) -> None:
        self.save(bill("1", RIGHT, total_amount=Decimal("5000.00")))  # does not add up: stopped
        self.save(bill("2", MISREAD))
        self.assertEqual(self.saved("BILL-2").draft.vendor_gstin, MISREAD)

    def test_a_bill_you_took_out_is_not_changed(self) -> None:
        self.save(bill("1", MISREAD, held_by_founder=True))
        self.save(bill("2"))
        self.assertEqual(self.saved("BILL-1").draft.vendor_gstin, MISREAD)

    def test_the_history_says_what_was_read(self) -> None:
        self.save(bill("1"), bill("2", FAR_OFF), bill("3", MISREAD, vendor_name="Nakoda Labels"))
        self.save(bill("4", vendor_name="Nakoda Labels"))  # shows what bill 3 should say
        self.save(bill("5", MISREAD))
        with self.store._db._connect() as conn:
            rows = conn.execute(
                "SELECT entity_id, detail FROM audit_events WHERE action = 'bill_corrected_by_itself'"
            ).fetchall()
        self.assertEqual(sorted(str(row["entity_id"]) for row in rows), ["BILL-3", "BILL-5"])
        for row in rows:
            self.assertIn(f"It was read as {MISREAD}", str(row["detail"]))


if __name__ == "__main__":
    unittest.main()
