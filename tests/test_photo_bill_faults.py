"""Faults that photos of genuine Indian bills showed on 25 December 2026.

The bills themselves stay out of this public project. Every name and number here is invented.
"""

from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal
from typing import Any

from src.ai.bill_extractor import (
    _draft_from_gemini_json,
    _is_sound_reading,
    _repair_gstin,
)
from src.ai.datalab_reader import BillReading
from src.ai.gstr2b_decisions import _gstin_checksum_char
from src.engine.purchase_bills import verify_and_book_purchase_bill
from src.schema import PurchaseBillDraft, PurchaseBillResult, PurchaseBillSource


def gst_number(first_14: str) -> str:
    return first_14 + _gstin_checksum_char(first_14)


SUPPLIER = gst_number("27AABCS5520K1Z")


def fields(**changed: Any) -> dict[str, Any]:
    return {
        "document_type": "gst_purchase_invoice",
        "vendor_name": "Sample Carton Works",
        "vendor_gstin": SUPPLIER,
        "invoice_no": "SCW/2627/118",
        "invoice_date": "2026-12-10",
        "hsn_or_sac": "481910",
        "description": "Corrugated boxes",
        "taxable_value": "970.00",
        "cgst": "87.30",
        "sgst": "87.30",
        "other_charges": "0",
        "round_off": "0.40",
        "total_amount": "1145.00",
        "confidence": "0.96",
        **changed,
    }


def draft(**changed: Any) -> PurchaseBillDraft:
    return _draft_from_gemini_json(
        fields(**changed),
        source=PurchaseBillSource.TEXT_PASTE,
        filename="bill.jpg",
        bill_id="PHOTO-1",
        ai_cost_inr=Decimal("0"),
        raw_excerpt="",
    )


def booked(bill: PurchaseBillDraft) -> PurchaseBillResult:
    return verify_and_book_purchase_bill(bill, brand_state="MH", today=date(2026, 12, 20))


def codes(bill: PurchaseBillDraft) -> set[str]:
    return {exception.code for exception in booked(bill).exceptions}


class DiscountTests(unittest.TestCase):
    def test_a_discount_already_taken_off_is_not_taken_off_again(self) -> None:
        """Gross 1,000, less 30: the bill prints both, and 970 as the taxable value."""
        bill = draft(other_charges="-30.00")
        self.assertEqual(bill.other_charges, Decimal("0.00"))
        self.assertEqual(bill.confidence, Decimal("0.96"))
        self.assertNotIn("BILL_ARITHMETIC_MISMATCH", codes(bill))
        self.assertEqual(booked(bill).total_amount, Decimal("1145.00"))

    def test_a_discount_after_gst_still_counts(self) -> None:
        bill = draft(other_charges="-30.00", total_amount="1115.00")
        self.assertEqual(bill.other_charges, Decimal("-30.00"))
        self.assertNotIn("BILL_ARITHMETIC_MISMATCH", codes(bill))

    def test_a_charge_that_the_total_leaves_out_is_still_asked_about(self) -> None:
        """The payable amount may be on another line, so Lemon does not decide this alone."""
        bill = draft(other_charges="30.00")
        self.assertEqual(bill.other_charges, Decimal("30.00"))
        self.assertIn("BILL_ARITHMETIC_MISMATCH", codes(bill))


class GstNumberTests(unittest.TestCase):
    def test_look_alikes_are_put_right_when_the_check_character_proves_it(self) -> None:
        ends_in_letter = next(
            code
            for n in range(1000, 9999)
            if (code := gst_number(f"27AABCS{n}K1Z"))[-1] == "O"
        )
        for right, misread in (
            (ends_in_letter, ends_in_letter[:-1] + "0"),
            (SUPPLIER, SUPPLIER.replace("AABCS5", "AABC55")),
            (SUPPLIER, SUPPLIER.replace("5520K", "S52OK")),
            (SUPPLIER, SUPPLIER[:13] + "2" + SUPPLIER[14]),
        ):
            with self.subTest(misread=misread):
                self.assertNotEqual(right, misread)
                self.assertEqual(_repair_gstin(misread), right)
                self.assertEqual(draft(vendor_gstin=misread).vendor_gstin, right)

    def test_any_other_misreading_stays_and_is_asked_about(self) -> None:
        misread = SUPPLIER.replace("5520", "5521")
        self.assertEqual(_repair_gstin(misread), misread)
        self.assertIn("INVALID_VENDOR_GSTIN", codes(draft(vendor_gstin=misread)))
        for text in ("", "27AABCS", "27AABCS5520K1Z?", SUPPLIER):
            self.assertEqual(_repair_gstin(text), text)


class HiddenNumberTests(unittest.TestCase):
    def test_a_bill_number_with_a_hidden_character_is_asked_about(self) -> None:
        hidden = "SCW/26?7/118"
        bill = draft(invoice_no=hidden)
        self.assertIn("UNCLEAR_INVOICE_NO", codes(bill))
        self.assertLessEqual(bill.confidence, Decimal("0.75"))
        page = f"GSTIN {SUPPLIER} Invoice No SCW/26 7/118 taxable 970.00 GST 18% total 1145.00"
        for number, is_sound in ((hidden, False), ("SCW/267/118", True)):
            reading = BillReading(fields(invoice_no=number), page, 1, Decimal("4"))
            self.assertEqual(_is_sound_reading(reading, page, is_known_bill=True), is_sound)


if __name__ == "__main__":
    unittest.main()
