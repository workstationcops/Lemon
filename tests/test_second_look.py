"""The date, the number, the name and the total of a photo need a second reader before Lemon books it.

The rule was tuned and judged on photos of genuine bills, which stay out of this public project.
Every name and number here is invented.
"""

from __future__ import annotations

import io
import unittest
from datetime import date
from decimal import Decimal
from typing import Any
from unittest.mock import patch

from PIL import Image, ImageDraw, ImageFont

from checks.fixed_day import hold_december_2026
from src.ai.bill_extractor import (
    _bill_number,
    _look_again,
    extract_and_screen_purchase_bill,
    look_at_saved_reading,
)
from src.ai.datalab_reader import BillReading
from src.ai.gateway import AIGateway
from src.cli import main
from src.ingest.page_reader import read_page_lines
from src.ingest.second_look import Doubt, SeenText, doubts, page_lines
from src.schema import (
    ExpenseCategory,
    PurchaseBillDraft,
    PurchaseBillResult,
    SafeEndState,
    VendorMemoryUpsertRequest,
    WorkspaceBillApproveRequest,
)
from src.schemas.bills import SELL_OR_USE_QUESTION
from tests.test_autopilot import CLEAN, DINNER, _Books

setUpModule = hold_december_2026

D = Decimal
PAGE = [
    "TAX INVOICE Original",
    "SHREE GANESH PACKAGING",
    "WORKS Plot 4, Vasai",
    "Bill No.SGP/991 Date: 14-12-26",
    "Due Date 24-12-2026 Challan 77 10/12/2026",
    "Corrugated mailer boxes 481910 500 20.00 10000.00",
    "CGST 250.00 SGST 250.00",
    "Grand Total 10,500.00",
]
RIGHT: dict[str, Any] = {
    "vendor_name": "Shree Ganesh Packaging Works",
    "invoice_no": "SGP/991",
    "invoice_date": date(2026, 12, 14),
    "total": D("10500.00"),
}


def doubted(lines: list[str] = PAGE, **changed: Any) -> tuple[str, ...]:
    return tuple(one.detail for one in doubts(lines, **(RIGHT | changed)))


class TestWhatThePageBearsOut(unittest.TestCase):
    def test_a_right_reading_is_confirmed(self) -> None:
        self.assertEqual(doubted(), ())

    def test_each_wrong_detail_is_noticed(self) -> None:
        for wrong in (
            {"invoice_date": date(2026, 12, 11)},
            {"invoice_no": "SGP/997"},
            {"invoice_no": "SGP/99"},
            {"vendor_name": "Shree Ganesh Packing Works"},
        ):
            with self.subTest(wrong=wrong):
                self.assertEqual(doubted(**wrong), tuple(wrong))

    def test_the_due_date_is_not_the_date_of_the_bill(self) -> None:
        self.assertEqual(doubted(invoice_date=date(2026, 12, 24)), ("invoice_date",))

    def test_a_named_date_beats_every_other_date_on_the_page(self) -> None:
        right, other = date(2026, 12, 14), date(2026, 12, 10)
        for page in (
            ["Date: 14-12-26", "Unpaid: 0001587 10-12-26 4,120.00"],  # older bills in the footer
            ["Inv. Date : 14/12/26", "PO Date: 10/12/26"],
            ["Bill Date 14-12-26", "Date: 10-12-26"],
            ["Dated 14-12-2026", "Ref. No. & Date: 77 dt. 10-12-2026"],
            ["Credit Note Date: 14-12-2026", "Original Invoice Date: 10-12-2026"],
            ["Credit Note Date: 14-12-2026", "Against Invoice No: SGP/11 dt 10-12-2026"],
            ["Invoice Date: 14-12-2026 Order Date: 10-12-2026"],
            ["Date: 14-12-2026", "L.R. Date: 10-12-2026", "Print Date: 10-12-2026"],
            ["Date of issue December 14, 2026", "Date due December 10, 2026"],
        ):
            with self.subTest(page=page):
                self.assertNotIn("invoice_date", doubted(page, invoice_date=right))
                self.assertEqual(
                    doubts(page, **(RIGHT | {"invoice_date": other}))[0],
                    Doubt("invoice_date", seen="14-12-2026", is_for_founder=True),
                )

    def test_a_date_without_a_label_still_counts_when_no_date_has_one(self) -> None:
        for page in (
            ["Invoice No. Dated", "KT/118 14-12-2026"],  # the label stands above its date
            ["PAN No. 14-12-2026", "Due Date 24-12-2026"],
            ["Payment date: 14-12-2026"],
        ):
            with self.subTest(page=page):
                self.assertNotIn("invoice_date", doubted(page))

    def test_a_label_above_its_date(self) -> None:
        page = ["Invoice No. Dated", "KT/118 14-12-2026", "Buyer's Order No. Dated", "77 10-12-2026"]
        self.assertNotIn("invoice_date", doubted(page))
        self.assertIn("invoice_date", doubted(page, invoice_date=date(2026, 12, 10)))

    def test_two_dates_with_the_same_label_prove_neither(self) -> None:
        """Two bills on one photo: the number of one must not go with the date of the other."""
        page = ["Bill No: A-1 Date: 14-12-2026", "Bill No: B-7 Date: 10-12-2026"]
        for day in (14, 10):
            found = doubts(page, **(RIGHT | {"invoice_date": date(2026, 12, day)}))[0]
            self.assertEqual(found, Doubt("invoice_date", is_for_founder=True))

    def test_day_and_month_swapped_is_noticed(self) -> None:
        page = ["Invoice Date: 03-12-2026"]
        self.assertNotIn("invoice_date", doubted(page, invoice_date=date(2026, 12, 3)))
        self.assertIn("invoice_date", doubted(page, invoice_date=date(2026, 3, 12)))

    def test_a_name_in_another_script_has_to_be_on_the_page_too(self) -> None:
        name = "श्री गणेश पैकेजिंग"
        self.assertEqual(doubted(vendor_name=name), ("vendor_name",))
        self.assertEqual(doubted([*PAGE, name], vendor_name=name), ())
        self.assertEqual(doubted(invoice_no="-"), ("invoice_no",))

    def test_the_number_of_another_paper_is_not_the_bill_number(self) -> None:
        others = ["Chln No.:9001 07/06/2026", "Whatsapp Order: 9000000001", "E-Way Bill No: 9002 77"]
        for number in ("9001", "9000000001", "9002 77"):
            with self.subTest(number=number):
                found = doubts([*PAGE, *others], **(RIGHT | {"invoice_no": number}))
                self.assertEqual(found, (Doubt("invoice_no", is_for_founder=True),))
        self.assertEqual(doubted([*PAGE, "Order No: SGP/991"]), ())  # also printed as its own

    def test_the_word_for_how_it_is_paid_is_not_part_of_the_number(self) -> None:
        for printed, number in (
            ("T-1001 /Credit", "T-1001"),
            ("104 (Cash)", "104"),
            ("INV/12/CASH", "INV/12/CASH"),
            ("CREDIT", "CREDIT"),
            (None, ""),
        ):
            self.assertEqual(_bill_number(printed), number)

    def test_dates_are_found_however_they_are_printed(self) -> None:
        for printed in ("14/12/2026", "14.12.26", "14-Dec-2026", "14 December 2026", "Dec 14, 2026",
                        "BILL1 14/12/2026 08:19", "2026-12-14"):  # fmt: skip
            with self.subTest(printed=printed):
                self.assertNotIn("invoice_date", doubted([f"Date {printed}"]))

    def test_a_short_number_inside_another_one_does_not_count(self) -> None:
        self.assertEqual(doubted(invoice_no="99"), ("invoice_no",))
        self.assertEqual(doubted([*PAGE, "Bill No: 99"], invoice_no="99"), ())

    def test_a_lost_decimal_point_is_noticed(self) -> None:
        self.assertEqual(doubted(total=D("1050000.00")), ("total_amount",))
        point_lost_twice = [line.replace("10,500.00", "1050000") for line in PAGE]
        self.assertEqual(doubted(point_lost_twice, total=D("1050000.00")), ("total_amount",))

    def test_a_total_in_whole_rupees_is_fine(self) -> None:
        self.assertEqual(doubted(["SGP/991 14-12-26", *PAGE[1:3], "Total 10500"]), ())

    def test_an_empty_page_confirms_nothing(self) -> None:
        self.assertEqual(
            doubted([]), ("invoice_date", "invoice_no", "vendor_name", "total_amount")
        )

    def test_pieces_are_put_back_on_their_lines(self) -> None:
        pieces = [
            SeenText("14-12-26", 400, 103, 20),
            SeenText("Total", 10, 200, 20),
            SeenText("Date:", 300, 100, 20),
        ]
        self.assertEqual(page_lines(pieces), ["Date: 14-12-26", "Total"])


def picture_of(lines: list[str], kind: str = "PNG") -> bytes:
    page = Image.new("RGB", (1240, max(900, 120 + 90 * len(lines))), "white")
    pen = ImageDraw.Draw(page)
    for number, line in enumerate(lines):
        pen.text((70, 60 + 90 * number), line, fill="black", font=ImageFont.load_default(size=34))
    raw = io.BytesIO()
    page.save(raw, kind)
    return raw.getvalue()


class TestTheFreeReader(unittest.TestCase):
    """The real reader, on a picture, without the internet."""

    def test_it_reads_a_photo_and_a_scanned_pdf(self) -> None:
        with patch("socket.socket.connect", side_effect=AssertionError("it went online")):
            for kind, mime in (("PNG", "image/png"), ("PDF", "application/pdf")):
                with self.subTest(kind=kind):
                    lines = read_page_lines(picture_of(PAGE, kind), mime)
                    assert lines is not None
                    self.assertEqual(doubted(lines), (), lines)
                    wrong_day = doubted(lines, invoice_date=date(2026, 12, 11))
                    self.assertEqual(wrong_day, ("invoice_date",))

    def test_a_photo_on_its_side_or_upside_down(self) -> None:
        photo = Image.open(io.BytesIO(picture_of(PAGE)))
        for turn in (90, 180, 270):
            with self.subTest(turn=turn):
                raw = io.BytesIO()
                photo.rotate(turn, expand=True).save(raw, "PNG")
                draft = look_at_saved_reading(
                    PurchaseBillDraft(**(CLEAN | {"extractor_mode": "live_test"})), raw.getvalue()
                )
                self.assertEqual(draft.unconfirmed, {})

    def test_the_packed_app_can_test_itself(self) -> None:
        self.assertEqual(main(["reader-check"]), 0)
        with patch("src.ingest.page_reader.read_page_lines", return_value=None):
            self.assertEqual(main(["reader-check"]), 1)

    def test_a_damaged_file_is_said_to_be_unreadable(self) -> None:
        with self.assertLogs("src.ingest.page_reader", "WARNING"):
            self.assertIsNone(read_page_lines(b"not a picture", "image/png"))


def scanned_pdf(photo: bytes, words: list[str]) -> bytes:
    """What a scanner app makes: the picture, and over it the words the app thinks it saw."""
    picture = Image.open(io.BytesIO(photo)).convert("RGB")
    raw = io.BytesIO()
    picture.save(raw, "JPEG", quality=90)
    text = " ".join(f"0 -18 Td ({word}) Tj" for word in words)
    page = f"q 595 0 0 842 0 0 cm /P Do Q BT 3 Tr /F 10 Tf 40 800 Td {text} ET".encode()
    wide, high = picture.size
    parts = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents 4 0 R"
        b"/Resources<</XObject<</P 5 0 R>>/Font<</F 6 0 R>>>>>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(page), page),
        b"<</Type/XObject/Subtype/Image/Width %d/Height %d/ColorSpace/DeviceRGB/BitsPerComponent 8"
        b"/Filter/DCTDecode/Length %d>>stream\n%s\nendstream"
        % (wide, high, len(raw.getvalue()), raw.getvalue()),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out = b"%PDF-1.4\n"
    starts = []
    for number, part in enumerate(parts, 1):
        starts.append(len(out))
        out += b"%d 0 obj%s endobj\n" % (number, part)
    table = b"".join(b"%010d 00000 n \n" % start for start in starts)
    return (
        out
        + b"xref\n0 7\n0000000000 65535 f \n"
        + table
        + b"trailer<</Size 7/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % len(out)
    )


class TestNoWayRoundIt(unittest.TestCase):
    """Every way a file comes in ends at the same check."""

    BILL = [
        "TAX INVOICE",
        "Vendor: Shree Ganesh Packaging Works",
        "Vendor GSTIN: 27AABCP3322K1ZI",
        "Buyer GSTIN: 27AABCL1234C1Z4",
        "Invoice No: SGP/2627/991",
        "Invoice Date: 2026-12-14",
        "HSN: 481910",
        "Description: Corrugated mailer boxes",
        "Taxable Value: 10000.00",
        "CGST: 250.00",
        "SGST: 250.00",
        "Total: 10500.00",
    ]
    FIELDS = {
        "document_type": "gst_purchase_invoice",
        "vendor_name": "Shree Ganesh Packaging Works",
        "vendor_gstin": "27AABCP3322K1ZI",
        "invoice_no": "SGP/2627/991",
        "invoice_date": "2026-12-11",  # misread
        "hsn_or_sac": "481910",
        "description": "Corrugated mailer boxes",
        "taxable_value": "10000.00",
        "cgst": "250.00",
        "sgst": "250.00",
        "total_amount": "10500.00",
    }

    def read(
        self, data: bytes, mime: str, text: str = "", **fields: str
    ) -> tuple[PurchaseBillDraft, list[str]]:
        """Datalab stands in with a wrong date, also in the words it says are on the page."""
        asked: list[str] = []
        said = "\n".join(self.BILL).replace("2026-12-14", "2026-12-11")

        def datalab(
            gateway: AIGateway, raw: bytes, *, mode: str, filename: str, mime_type: str
        ) -> tuple[BillReading, Decimal]:
            asked.append(mode)
            return BillReading(self.FIELDS | fields, said, 1, D("4")), D("0.17")

        with patch.object(AIGateway, "read_bill_file", datalab):
            draft, _ = extract_and_screen_purchase_bill(
                raw_text=text,
                file_bytes=data,
                mime_type=mime,
                filename="bill",
                brand_name="Lemon Apparel",
                brand_gstin="27AABCL1234C1Z4",
                founder_chose_file=True,
            )
        return draft, asked

    def assertDateAsked(self, draft: PurchaseBillDraft) -> None:
        self.assertEqual(draft.invoice_date, date(2026, 12, 11))
        self.assertEqual(draft.unconfirmed, {"invoice_date": "14-12-2026"})

    def test_a_photo(self) -> None:
        self.assertDateAsked(self.read(picture_of(self.BILL), "image/png")[0])

    def test_a_scan_whose_app_added_misread_words(self) -> None:
        words = [line.replace("2026-12-14", "2026-12-11") for line in self.BILL]
        scan = scanned_pdf(picture_of(self.BILL), words)
        draft, asked = self.read(scan, "application/pdf", "\n".join(words))
        self.assertEqual((asked, draft.extractor_mode), ([], "deterministic_text"))
        self.assertDateAsked(draft)

    def test_a_scan_with_only_the_name_of_the_app_in_it(self) -> None:
        scan = scanned_pdf(picture_of(self.BILL), ["Scanned with a scanner app on a phone"])
        draft, asked = self.read(
            scan, "application/pdf", "Scanned with a scanner app on a phone"
        )
        self.assertEqual(asked, ["fast"])
        self.assertGreaterEqual(draft.confidence, D("0.90"))  # read like any photo
        self.assertDateAsked(draft)

    def test_a_digital_bill_that_only_the_ai_could_read(self) -> None:
        odd = [
            line.replace("Invoice No:", "Our ref").replace("CGST: 250.00", "Central 2.5% 250.00")
            for line in self.BILL
        ]
        with patch("src.ingest.page_reader.read_page_lines") as free_reader:
            draft, asked = self.read(b"%PDF-", "application/pdf", "\n".join(odd))
        self.assertTrue(asked)
        free_reader.assert_not_called()  # its own text is better than any reader
        self.assertDateAsked(draft)

    def test_a_photo_that_was_hard_to_read(self) -> None:
        draft, _ = self.read(picture_of(self.BILL), "image/png", total_amount="10700.00")
        self.assertLess(draft.confidence, D("0.90"))
        self.assertIn("invoice_date", draft.unconfirmed)

    def test_a_reading_saved_by_an_older_lemon(self) -> None:
        old = PurchaseBillDraft(
            **(CLEAN | {"invoice_no": "SGP/2627/991", "extractor_mode": "live_old"})
        )
        wrong = old.model_copy(update={"invoice_date": date(2026, 12, 11)})
        photo = picture_of(self.BILL)
        self.assertTrue(look_at_saved_reading(old, photo).details_confirmed)
        self.assertDateAsked(look_at_saved_reading(wrong, photo))
        text = "\n".join(self.BILL).encode()
        self.assertDateAsked(look_at_saved_reading(wrong, text))


class TestTheThirdReader(unittest.TestCase):
    def look(
        self,
        lines: list[str] | None,
        third: PurchaseBillDraft | None = None,
        **read: Any,
    ) -> tuple[PurchaseBillDraft, int]:
        asked: list[int] = []

        def ask() -> PurchaseBillDraft | None:
            asked.append(1)
            return third

        draft = _look_again(
            PurchaseBillDraft(**(CLEAN | read)), read_lines=lambda _: lines, ask_third=ask
        )
        return draft, len(asked)

    def test_a_confirmed_bill_costs_nothing_more(self) -> None:
        draft, asked = self.look(PAGE)
        self.assertEqual((draft.unconfirmed, draft.details_confirmed, asked), ({}, True, 0))

    def test_a_third_reader_that_agrees_settles_it(self) -> None:
        hidden = [line.replace("14-12-26", "**-12-26") for line in PAGE]
        third = PurchaseBillDraft(**(CLEAN | {"ai_cost_inr": D("0.92")}))
        draft, asked = self.look(hidden, third)
        self.assertEqual((draft.unconfirmed, draft.details_confirmed, asked), ({}, True, 1))
        self.assertEqual(draft.ai_cost_inr, D("0.9200"))

    def test_what_the_third_reader_saw_instead_is_kept_for_the_question(self) -> None:
        third = PurchaseBillDraft(**CLEAN)
        draft, _ = self.look(PAGE, third, invoice_date=date(2026, 12, 11), invoice_no="SGP/997")
        self.assertEqual(
            draft.unconfirmed, {"invoice_date": "14-12-2026", "invoice_no": "SGP/991"}
        )
        self.assertEqual(draft.invoice_no, "SGP/997")  # never changed behind the founder's back
        self.assertFalse(draft.details_confirmed)

    def test_no_ai_settles_which_date_is_the_right_one(self) -> None:
        """Two AI readers picked the same wrong date of a genuine bill."""
        page = [*PAGE, "Unpaid: 0001587 10-12-26 4,120.00"]
        third = PurchaseBillDraft(**(CLEAN | {"invoice_date": date(2026, 12, 10)}))
        draft, asked = self.look(page, third, invoice_date=date(2026, 12, 10))
        self.assertEqual((draft.unconfirmed, asked), ({"invoice_date": "14-12-2026"}, 0))

    def test_two_ai_readers_cannot_overrule_a_clearly_labelled_date(self) -> None:
        wrong = {"invoice_date": date(2026, 12, 11)}
        draft, asked = self.look(PAGE, PurchaseBillDraft(**(CLEAN | wrong)), **wrong)
        self.assertEqual((draft.unconfirmed, asked), ({"invoice_date": "14-12-2026"}, 0))

    def test_two_ai_readers_cannot_vouch_for_each_other(self) -> None:
        """The free reader is broken, or saw nothing of this bill."""
        third = PurchaseBillDraft(**CLEAN)
        for page in (None, [], ["a photo of a cat"]):
            with self.subTest(page=page):
                draft, asked = self.look(page, third)
                self.assertEqual((len(draft.unconfirmed), asked), (4, 0))
                self.assertFalse(draft.details_confirmed)

    def test_nobody_left_to_ask_means_the_founder_is_asked(self) -> None:
        for lines in (None, []):
            draft, _ = self.look(lines)
            self.assertEqual(
                list(draft.unconfirmed),
                ["invoice_date", "invoice_no", "vendor_name", "total_amount"],
            )


class TestTheQuestion(_Books):
    def card(self, bill_id: str) -> dict[str, Any]:
        items = self.client.get("/api/v1/founder/inbox").json()["items"]
        return next(one for one in items if one["action_payload"].get("bill_id") == bill_id)

    def send(self, bill_id: str, **body: Any) -> PurchaseBillResult:
        answer = self.client.post(
            f"/api/v1/workspace/bills/{bill_id}/approve", json={"founder_approved": True} | body
        )
        return PurchaseBillResult.model_validate(answer.json()["bill"])

    def test_a_confirmed_photo_is_booked_and_says_why(self) -> None:
        result = self.save(details_confirmed=True)
        self.assertBooked(result)
        self.assertIn("the date, bill number and total were checked twice", result.auto_booked_reason)

    def test_one_clear_question_and_only_that_field(self) -> None:
        self.assertAsked(self.save(bill_id="A", unconfirmed={"invoice_date": "11-12-2026"}))
        card = self.card("A")
        self.assertEqual(
            card["title"], "Check the date on the bill from Shree Ganesh Packaging Works"
        )
        self.assertEqual(
            card["plain_reason"],
            "Lemon read the date 14-12-2026, but another reader saw 11-12-2026. Compare it "
            "with the bill, correct it if it is wrong, and save.",
        )
        self.assertEqual(card["action_kind"], "edit_bill")
        self.assertEqual(card["action_payload"]["choices"], [])
        self.assertFalse(card["action_payload"]["clean_approvable"])
        self.assertEqual(
            [one["code"] for one in card["action_payload"]["problems"]], ["DATE_NOT_CONFIRMED"]
        )

    def test_two_details_make_one_card(self) -> None:
        self.save(bill_id="A", unconfirmed={"invoice_no": "", "total_amount": ""})
        card = self.card("A")
        self.assertIn("Check 2 details on the bill from", card["title"])
        self.assertIn("the bill number SGP/991", card["plain_reason"])
        self.assertIn("a total of ₹10,500,", card["plain_reason"])
        self.assertEqual(card["plain_reason"].count("Compare"), 1)

    def test_the_corrected_date_is_what_gets_booked(self) -> None:
        self.save(bill_id="A", unconfirmed={"invoice_date": ""})
        result = self.send("A", invoice_date="2026-12-11")
        self.assertIs(result.safe_end_state, SafeEndState.AUTO_VERIFIED, result.exceptions)
        saved = next(
            one for one in self.store.get_workspace_state().verified_bills if one.bill_id == "A"
        )
        self.assertEqual(saved.draft.invoice_date, date(2026, 12, 11))
        self.assertEqual(saved.draft.unconfirmed, {})

    def test_a_bill_that_was_hard_to_read_is_asked_about_once(self) -> None:
        self.save(bill_id="A", confidence=D("0.75"), unconfirmed={"invoice_date": ""})
        card = self.card("A")
        self.assertIn("so check the amounts too.", card["plain_reason"])
        self.assertFalse(card["action_payload"]["clean_approvable"])
        self.assertEqual(self.store.approve_clean_bills()[0], [])
        result = self.send("A", invoice_date="2026-12-14")
        self.assertIs(result.safe_end_state, SafeEndState.AUTO_VERIFIED, result.exceptions)

    def test_a_plain_yes_does_not_answer_it(self) -> None:
        self.save(bill_id="A", unconfirmed={"invoice_no": "SGP/997"})
        for _ in range(2):
            self.assertAsked(self.send("A"))
        self.store.approve_or_update_bill("A", WorkspaceBillApproveRequest(founder_approved=True))
        self.assertIn("Check the bill number", self.card("A")["title"])

    def test_it_comes_before_other_questions_and_does_not_answer_them(self) -> None:
        questions: tuple[tuple[dict[str, Any], str], ...] = (
            (DINNER | {"company_on_bill": False}, "food or personal use?"),
            (
                CLEAN
                | {
                    "tax_classifier_needs_review": True,
                    "tax_classifier_reason": SELL_OR_USE_QUESTION,
                },
                "What did you buy",
            ),
        )
        for number, (bill, following) in enumerate(questions):
            with self.subTest(following=following):
                name = f"Q{number}"
                self.save(bill, bill_id=name, unconfirmed={"invoice_date": ""})
                self.assertIn("Check the date", self.card(name)["title"])
                self.assertAsked(self.send(name, invoice_date="2026-12-14"))
                self.assertIn(following, self.card(name)["title"])

    def test_a_trusted_supplier_does_not_skip_it(self) -> None:
        self.save(bill_id="A", founder_approved=True)
        self.store.upsert_vendor_memory(
            VendorMemoryUpsertRequest(
                vendor_name=CLEAN["vendor_name"],
                vendor_gstin=CLEAN["vendor_gstin"],
                expense_category=ExpenseCategory.PACKAGING_GOODS,
                auto_confirm=True,
            )
        )
        trusted = self.save(bill_id="B", invoice_no="SGP/992")
        self.assertIs(trusted.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertAsked(self.save(bill_id="C", invoice_no="SGP/993", unconfirmed={"invoice_no": ""}))

    def test_every_question_opens_its_own_field_on_the_screen(self) -> None:
        from src.engine.purchase_bills import UNCONFIRMED_CODES

        with open("frontend/src/lib/billQuestions.ts", encoding="utf-8") as page:
            text = page.read()
        for code in UNCONFIRMED_CODES:
            self.assertIn(f"  {code}: [", text)


if __name__ == "__main__":
    unittest.main()
