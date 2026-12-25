"""The date a supplier filed is compared with the date in the books, and last year's bill with the
same number is never taken for this year's."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.gstr2b import ReportedInvoices, may_be_same_bill, reconcile_gstr2b
from src.ingest.gstr2b_json import parse_gstr2b_json
from src.schema import (
    BrandProfileUpdateRequest,
    GSTR2BDocument,
    GSTR2BInvoice,
    GSTR2BReconResult,
    PurchaseBillDraft,
    PurchaseBillSource,
)
from tests.test_ship_return_rules import _gstr2b_json, _mk_gstin

setUpModule = hold_december_2026

BRAND_GSTIN = "27AABCL1234C1Z4"
VENDOR_GSTIN = _mk_gstin("27", "AABCF1234C")

READ_BY_AI = "live_datalab-extract-fast"


def record(day: str, number: str = "12", taxable: str = "10000.00") -> dict[str, str]:
    """One invoice of the GST file, day first as the portal prints it."""
    tax = str((D(taxable) * D("0.09")).quantize(D("0.01")))
    return {
        "ctin": VENDOR_GSTIN,
        "trdnm": "Cotton Mill",
        "inum": number,
        "dt": day,
        "txval": taxable,
        "cgst": tax,
        "sgst": tax,
    }


def bill(
    day: date | None, taxable: str = "10000.00", **changed: Any
) -> PurchaseBillDraft:
    amount = D(taxable)
    tax = (amount * D("0.09")).quantize(D("0.01"))
    fields: dict[str, Any] = {
        "bill_id": "NOW",
        "source": PurchaseBillSource.WHATSAPP_PHOTO,
        "extractor_mode": READ_BY_AI,
        "vendor_name": "Cotton Mill",
        "vendor_gstin": VENDOR_GSTIN,
        "invoice_no": "12",
        "invoice_date": day,
        "hsn_or_sac": "610910",
        "description": "Cotton fabric",
        "taxable_value": amount,
        "cgst": tax,
        "sgst": tax,
        "total_amount": amount + 2 * tax,
        "founder_approved": True,
    }
    return PurchaseBillDraft(**(fields | changed))


def check(
    bills: list[PurchaseBillDraft],
    records: list[dict[str, str]],
    period: str = "122026",
) -> GSTR2BReconResult:
    return reconcile_gstr2b(
        parse_gstr2b_json(_gstr2b_json(records, period=period)),
        bills,
        brand_state="MH",
        brand_gstin=BRAND_GSTIN,
        booking_date=date(2026, 12, 20),
    )


class TestNumbersStartAgainEveryYear(unittest.TestCase):
    LAST_YEAR = bill(
        date(2026, 2, 10), "7000.00", bill_id="OLD", details_confirmed=True
    )
    NOW = bill(date(2026, 12, 10), details_confirmed=True)

    def test_last_years_bill_never_takes_this_years_record(self) -> None:
        for bills in ([self.LAST_YEAR, self.NOW], [self.NOW, self.LAST_YEAR]):
            with self.subTest(first=bills[0].bill_id):
                result = check(bills, [record("10-12-2026")])
                self.assertEqual(result.safe_claimable_itc_table_4a5, D("1800.00"))
                self.assertEqual(result.exceptions, ())
                self.assertEqual(result.whatsapp_nudges, ())
                self.assertEqual(
                    [i.invoice_date for i in result.items], [date(2026, 12, 10)]
                )

    def test_a_bill_you_have_not_added_is_not_covered_by_last_years(self) -> None:
        same_price = self.LAST_YEAR.model_copy(
            update={
                k: getattr(self.NOW, k)
                for k in ("taxable_value", "cgst", "sgst", "total_amount")
            }
        )
        for old in (self.LAST_YEAR, same_price):
            result = check([old], [record("10-12-2026")])
            self.assertEqual(
                [e.code for e in result.exceptions], ["INVOICE_ONLY_IN_GSTR2B"]
            )
            self.assertEqual(result.unbooked_only_in_2b_itc, D("1800.00"))
            self.assertEqual(result.date_questions, ())

    def test_one_file_can_hold_both_years(self) -> None:
        """A supplier files an old bill late, in the month of the new bill with that number."""
        may = bill(date(2026, 3, 20), bill_id="MAR", details_confirmed=True)
        result = check([may, self.NOW], [record("10-12-2026"), record("20-03-2026")])
        self.assertNotIn(
            "DUPLICATE_GSTR2B_INVOICE", {e.code for e in result.exceptions}
        )
        self.assertEqual(
            {(i.invoice_date, i.gstr2b_tax) for i in result.items},
            {(date(2026, 12, 10), D("1800.00")), (date(2026, 3, 20), D("1800.00"))},
        )

    def test_a_real_double_in_the_file_is_still_found(self) -> None:
        result = check([self.NOW], [record("10-12-2026"), record("10-12-2026")])
        self.assertIn("DUPLICATE_GSTR2B_INVOICE", {e.code for e in result.exceptions})

    def test_a_date_a_day_off_around_31_march_is_the_same_bill(self) -> None:
        self.assertTrue(may_be_same_bill(date(2026, 3, 31), date(2026, 4, 1)))
        self.assertFalse(may_be_same_bill(date(2026, 3, 31), date(2026, 12, 1)))
        result = check(
            [bill(date(2026, 3, 31), details_confirmed=True)],
            [record("01-04-2026")],
            "042026",
        )
        self.assertEqual(result.missing_in_2b_count, 0)
        self.assertEqual(
            [q.filed_date for q in result.date_questions], [date(2026, 4, 1)]
        )

    def test_reported_invoices_by_year(self) -> None:
        file = ReportedInvoices(
            [(VENDOR_GSTIN, "INV-0012", date(2026, 12, 10)), ("", "9", None)]
        )
        self.assertTrue(file.has(VENDOR_GSTIN.lower(), "inv/12", date(2026, 4, 1)))
        self.assertTrue(file.has(VENDOR_GSTIN, "INV-0012", None))
        self.assertFalse(file.has(VENDOR_GSTIN, "INV-0012", date(2026, 2, 10)))
        self.assertFalse(file.has("", "9", None))


class TestWhenLemonAsks(unittest.TestCase):
    def asked(self, day: date, filed: str, **changed: Any) -> list[tuple[date, date]]:
        result = check([bill(day, **changed)], [record(filed)])
        return [(q.books_date, q.filed_date) for q in result.date_questions]

    def test_the_same_date_is_never_a_question(self) -> None:
        self.assertEqual(self.asked(date(2026, 12, 10), "10-12-2026"), [])

    def test_a_date_that_only_an_ai_read(self) -> None:
        pair = [(date(2026, 12, 11), date(2026, 12, 10))]
        self.assertEqual(self.asked(date(2026, 12, 11), "10-12-2026"), pair)
        self.assertEqual(
            self.asked(date(2026, 12, 11), "10-12-2026", details_confirmed=True), []
        )

    def test_a_typed_date_is_asked_about_and_a_digital_one_is_not(self) -> None:
        mode = {"extractor_mode": "deterministic_text"}
        typed = {**mode, "source": PurchaseBillSource.MANUAL_ENTRY}
        digital = {**mode, "source": PurchaseBillSource.PDF_DIGITAL}
        self.assertEqual(len(self.asked(date(2026, 12, 11), "10-12-2026", **typed)), 1)
        self.assertEqual(self.asked(date(2026, 12, 11), "10-12-2026", **digital), [])

    def test_another_month_is_always_asked_about(self) -> None:
        result = check(
            [bill(date(2026, 11, 10), details_confirmed=True)], [record("10-12-2026")]
        )
        self.assertEqual(len(result.date_questions), 1)
        self.assertIn("GST_RECORD_DATE_DIFFERS", {e.code for e in result.exceptions})

    def test_within_one_month_the_return_does_not_wait(self) -> None:
        result = check([bill(date(2026, 12, 11))], [record("10-12-2026")])
        self.assertEqual((len(result.date_questions), result.exceptions), (1, ()))
        self.assertEqual(result.safe_claimable_itc_table_4a5, D("1800.00"))

    def test_a_misread_year(self) -> None:
        self.assertEqual(len(self.asked(date(2025, 12, 10), "10-12-2026")), 1)
        self.assertEqual(
            self.asked(date(2025, 12, 10), "10-12-2026", details_confirmed=True), []
        )
        self.assertEqual(
            self.asked(date(2025, 12, 10), "10-12-2026", taxable="7000.00"), []
        )

    def test_the_record_of_another_bill_is_not_held_against_this_one(self) -> None:
        old = bill(date(2025, 12, 10), bill_id="OLD")
        result = check([old, bill(date(2026, 12, 10))], [record("10-12-2026")])
        self.assertEqual(result.date_questions, ())

    def test_a_bill_that_is_not_in_the_books_yet_has_its_own_question(self) -> None:
        waiting = bill(
            date(2026, 12, 11), founder_approved=False, unconfirmed={"invoice_date": ""}
        )
        self.assertEqual(check([waiting], [record("10-12-2026")]).date_questions, ())

    def test_a_credit_note_is_compared_with_the_notes(self) -> None:
        note = GSTR2BInvoice(
            supplier_gstin=VENDOR_GSTIN,
            supplier_name="Cotton Mill",
            doc_type="CN",
            invoice_no="CN-7",
            invoice_date=date(2026, 12, 10),
            taxable_value=D("1000.00"),
            cgst=D("90.00"),
            sgst=D("90.00"),
            section="cdnr",
        )
        file = GSTR2BDocument(
            recipient_gstin=BRAND_GSTIN,
            return_period="122026",
            credit_debit_notes=(note,),
        )
        mine = bill(
            date(2026, 12, 1), "1000.00", invoice_no="CN-7", is_credit_note=True
        )
        result = reconcile_gstr2b(
            file, [mine], brand_state="MH", brand_gstin=BRAND_GSTIN
        )
        self.assertEqual(
            [(q.filed_date, q.gst) for q in result.date_questions],
            [(date(2026, 12, 10), D("180.00"))],
        )


class TestTheCard(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = WorkspaceStore(Path(folder.name) / "dates.db")
        self.store.update_brand_profile(
            BrandProfileUpdateRequest(
                brand_name="Lemon Apparel", brand_gstin=BRAND_GSTIN, brand_state="MH"
            )
        )
        set_workspace_store(self.store)
        self.addCleanup(set_workspace_store, None)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.client.headers["X-Lemon-CSRF"] = token

    def add_gst_file(self, *records: dict[str, str]) -> None:
        reply = self.client.post(
            "/api/v1/workspace/gstr2b/save",
            json={"gstr2b_json": _gstr2b_json(list(records), period="122026")},
        )
        self.assertIn(reply.status_code, (200, 422), reply.text)
        self.assertTrue(
            reply.json().get("workspace", {}).get("latest_gstr2b_recon"), reply.text
        )

    def add(self, day: date, **changed: Any) -> None:
        self.store.bills.save_purchase_bills(
            [bill(day, **changed)], booking_date=date(2026, 12, 20)
        )

    def cards(self) -> list[dict[str, Any]]:
        found = [
            i
            for i in self.client.get("/api/v1/founder/inbox").json()["items"]
            if i["category"] != "deadline"
        ]
        return sorted(found, key=lambda one: str(one["id"]))

    def answer(self, body: dict[str, Any], bill_id: str = "NOW") -> None:
        reply = self.client.post(
            f"/api/v1/workspace/bills/{bill_id}/approve", json=body
        )
        self.assertEqual(reply.status_code, 200, reply.text)

    def date_in_books(self) -> date | None:
        (kept,) = self.store.get_workspace_state().verified_bills
        return kept.draft.invoice_date

    def test_the_suppliers_date_with_one_press(self) -> None:
        self.add(date(2026, 12, 11))
        self.add_gst_file(record("10-12-2026"))
        (card,) = self.cards()
        self.assertEqual(card["title"], "Check the date of Cotton Mill bill 12")
        self.assertIn("Your books say 11 Dec 2026 for bill 12", card["plain_reason"])
        self.assertIn("filed it as 10 Dec 2026", card["plain_reason"])
        self.assertNotIn("which month", card["plain_reason"])
        (choice,) = card["action_payload"]["choices"]
        self.assertEqual(choice["label"], "Use 10 Dec 2026")
        self.answer(choice["body"])
        self.assertEqual(self.date_in_books(), date(2026, 12, 10))
        self.assertEqual(self.cards(), [])

    def test_your_date_stays_and_is_asked_about_once(self) -> None:
        self.add(date(2026, 12, 11))
        self.add_gst_file(record("10-12-2026"))
        (card,) = self.cards()
        payload = card["action_payload"]
        # What the page sends: everything on the form, and that the dates were compared.
        self.answer(
            {"founder_approved": True, "invoice_date": "2026-12-11"}
            | payload["main_body"]
        )
        self.assertEqual((self.date_in_books(), self.cards()), (date(2026, 12, 11), []))
        self.add_gst_file(record("10-12-2026"))  # the same file again
        self.assertEqual(self.cards(), [])
        self.add_gst_file(record("09-12-2026"))  # the supplier corrected it
        self.assertEqual(len(self.cards()), 1)

    def test_any_other_edit_does_not_answer_it(self) -> None:
        self.add(date(2026, 12, 11))
        self.add_gst_file(record("10-12-2026"))
        self.answer(
            {
                "founder_approved": True,
                "invoice_date": "2026-12-11",
                "description": "Cloth",
            }
        )
        self.assertEqual(len(self.cards()), 1)

    def test_a_wrong_month_is_not_called_a_late_bill(self) -> None:
        self.add(date(2026, 11, 10), details_confirmed=True)
        self.add_gst_file(record("10-12-2026"))
        (card,) = self.cards()
        self.assertEqual((card["id"], card["urgency"]), ("bill-date-NOW", "high"))
        self.assertIn("which month the bill belongs to", card["plain_reason"])
        with self.subTest("the supplier is right"):
            self.answer(card["action_payload"]["choices"][0]["body"])
            self.assertEqual(self.cards(), [])
            (kept,) = self.store.get_workspace_state(
                return_period="122026"
            ).verified_bills
            self.assertEqual(kept.return_period, "122026")

    def test_a_bill_that_really_was_filed_late_is_asked_about_next(self) -> None:
        self.add(date(2026, 11, 10), details_confirmed=True)
        self.add_gst_file(record("10-12-2026"))
        (card,) = self.cards()
        self.answer(
            {"founder_approved": True, "invoice_date": "2026-11-10"}
            | card["action_payload"]["main_body"]
        )
        self.assertEqual(
            [c["action_kind"] for c in self.cards()], ["confirm_late_credit"]
        )

    def test_a_date_changed_by_hand_is_no_longer_seen_on_the_page(self) -> None:
        self.add(date(2026, 12, 10), details_confirmed=True)
        self.answer({"founder_approved": True, "invoice_date": "2026-12-01"})
        self.add_gst_file(record("10-12-2026"))
        self.assertEqual(len(self.cards()), 1)

    def test_a_typo_is_corrected_on_this_years_bill(self) -> None:
        """Both years have a bill 12, and the supplier filed this year's as 12A."""
        self.add(date(2026, 2, 10), bill_id="OLD", taxable="7000.00", details_confirmed=True)
        self.add(date(2026, 12, 10), details_confirmed=True)
        self.add_gst_file(record("10-12-2026", number="12A"))
        reply = self.client.post(
            "/api/v1/workspace/gstr2b/near-match/confirm",
            json={
                "supplier_gstin": VENDOR_GSTIN,
                "books_invoice_no": "12",
                "gstr2b_invoice_no": "12A",
                "decision": "confirm",
                "return_period": "122026",
            },
        )
        self.assertEqual(reply.status_code, 200, reply.text)
        kept = {b.bill_id: b.draft.invoice_no for b in self.store.get_workspace_state().verified_bills}
        self.assertEqual(kept, {"OLD": "12", "NOW": "12A"})

    def test_two_years_in_the_books(self) -> None:
        self.add(
            date(2026, 2, 10), bill_id="OLD", taxable="7000.00", details_confirmed=True
        )
        self.add(date(2026, 12, 10), details_confirmed=True)
        self.add_gst_file(record("10-12-2026"))
        self.assertEqual(self.cards(), [])
        self.assertEqual(
            self.store.get_workspace_state().latest_gstr2b_recon.safe_claimable_itc_table_4a5,
            D("1800.00"),
        )
        listed = self.client.get("/api/v1/filing/credit-choices/122026").json()
        self.assertEqual([row["bill_id"] for row in listed["bills"]], ["NOW"], listed)


if __name__ == "__main__":
    unittest.main()
