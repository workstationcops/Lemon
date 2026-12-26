"""The government's QR code on a bill, as an exact second reader."""

from __future__ import annotations

import io
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from checks.ship_scenarios.invoice_qr import drawn_code, signed_code, with_codes
from src.ai.bill_extractor import extract_and_screen_purchase_bill, look_at_saved_reading
from src.ai.datalab_reader import BillReading
from src.ai.gateway import AIGateway
from src.ai.gstr2b_decisions import _is_valid_gstin
from src.api.deps import set_workspace_store
from src.api.main import app
from src.db.store import WorkspaceStore
from src.ingest.invoice_qr import InvoiceCode, check_with_code, parse_code, read_invoice_codes
from src.schema import BrandProfileUpdateRequest, PurchaseBillDraft, SafeEndState
from tests.test_second_look import TestNoWayRoundIt, picture_of, scanned_pdf

BILL, FIELDS = TestNoWayRoundIt.BILL, TestNoWayRoundIt.FIELDS
OWN, SUPPLIER, STRANGER = "27AABCL1234C1Z4", "27AABCP3322K1ZI", "27AAACB5566D1ZU"
RIGHT = {
    "SellerGstin": SUPPLIER,
    "BuyerGstin": OWN,
    "DocNo": "SGP/2627/991",
    "DocTyp": "INV",
    "DocDt": "14/12/2026",
    "TotInvVal": 10500.00,
    "ItemCnt": 1,
    "MainHsnCode": "481910",
    "Irn": "a" * 64,
    "IrnDt": "2026-12-14 12:33:00",
}


def signed(**changed: Any) -> str:
    """The code of the bill, with these fields changed. None leaves a field out."""
    return signed_code({key: value for key, value in {**RIGHT, **changed}.items() if value is not None})


def photo(*codes: str, lines: list[str] = BILL) -> bytes:
    return with_codes(picture_of(lines), *codes)


def digital_pdf(lines: list[str], code: str) -> bytes:
    """A PDF from invoice software: real words, and the code as a small picture."""
    raw = io.BytesIO()
    drawn_code(code, 700).save(raw, "JPEG", quality=95)
    words = " ".join(f"0 -18 Td ({line}) Tj" for line in lines)
    page = f"q 110 0 0 110 440 700 cm /P Do Q BT /F 10 Tf 40 800 Td {words} ET".encode()
    parts = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]/Contents 4 0 R"
        b"/Resources<</XObject<</P 5 0 R>>/Font<</F 6 0 R>>>>>>",
        b"<</Length %d>>stream\n%s\nendstream" % (len(page), page),
        b"<</Type/XObject/Subtype/Image/Width 700/Height 700/ColorSpace/DeviceRGB"
        b"/BitsPerComponent 8/Filter/DCTDecode/Length %d>>stream\n%s\nendstream"
        % (len(raw.getvalue()), raw.getvalue()),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out, starts = b"%PDF-1.4\n", []
    for number, part in enumerate(parts, 1):
        starts.append(len(out))
        out += b"%d 0 obj%s endobj\n" % (number, part)
    table = b"".join(b"%010d 00000 n \n" % start for start in starts)
    tail = b"trailer<</Size 7/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % len(out)
    return out + b"xref\n0 7\n0000000000 65535 f \n" + table + tail


_MANY_AT_ONCE = """
from concurrent.futures import ThreadPoolExecutor
from src.ingest.invoice_qr import read_invoice_codes
from src.ingest.page_reader import pages
from tests.test_invoice_qr import BILL, digital_pdf, signed
pdf = digital_pdf(BILL, signed())
def look(number):
    if number % 2:
        return len(read_invoice_codes(pdf, "application/pdf"))
    return len(list(pages(pdf, "application/pdf")))
with ThreadPoolExecutor(8) as pool:
    print(sum(pool.map(look, range(240))))
"""


class TestTheCode(unittest.TestCase):
    def test_what_is_in_it(self) -> None:
        code = parse_code(signed(TotInvVal=16655.99, DocTyp="CRN"))
        day = date(2026, 12, 14)
        self.assertEqual(
            code, InvoiceCode(SUPPLIER, OWN, "SGP/2627/991", day, D("16655.99"), True)
        )

    def test_any_other_code_is_left_alone(self) -> None:
        for text in (
            "upi://pay?pa=shop@bank&am=10500",
            "https://example.com/a.b.c",
            "a.b.c",
            signed(DocNo=None),
            signed(DocDt="2026-14-12"),
            signed(TotInvVal="ten"),
            signed(TotInvVal=0),
            "e30.e30.e30",
            "",
        ):
            with self.subTest(text[:30]):
                self.assertIsNone(parse_code(text))

    def test_it_is_found_on_a_photo_a_scan_and_a_digital_bill(self) -> None:
        text = signed()
        for kind, data, mime in (
            ("photo", photo(text), "image/png"),
            ("scan", scanned_pdf(photo(text), BILL), "application/pdf"),
            ("digital", digital_pdf(BILL, text), "application/pdf"),
        ):
            with self.subTest(kind):
                self.assertEqual(read_invoice_codes(data, mime), (parse_code(text),))

    def test_many_pdfs_at_the_same_time(self) -> None:
        """Add files reads several at once. In its own process, because a mistake here crashes it."""
        run = subprocess.run(  # noqa: S603
            [sys.executable, "-W", "ignore", "-c", _MANY_AT_ONCE],
            capture_output=True, text=True, timeout=120, cwd=Path(__file__).parents[1],
        )  # fmt: skip
        self.assertEqual((run.returncode, run.stdout.strip()), (0, "240"), run.stderr[-500:])

    def test_a_file_without_one_or_a_damaged_file(self) -> None:
        self.assertEqual(read_invoice_codes(picture_of(BILL), "image/png"), ())
        with self.assertLogs("src.ingest.invoice_qr", "WARNING"):
            self.assertEqual(read_invoice_codes(b"%PDF-broken", "application/pdf"), ())


class TestComparing(unittest.TestCase):
    def draft(self, **changed: Any) -> PurchaseBillDraft:
        values: dict[str, Any] = {
            "vendor_name": "Shree Ganesh Packaging Works",
            "vendor_gstin": SUPPLIER,
            "invoice_no": "SGP/2627/991",
            "invoice_date": date(2026, 12, 14),
            "total_amount": D("10500.00"),
        }
        return PurchaseBillDraft(**{**values, **changed})

    def compared(
        self, draft: PurchaseBillDraft, *codes: str, lines: list[str] = BILL
    ) -> PurchaseBillDraft:
        found = [code for text in codes or (signed(),) if (code := parse_code(text))]
        return check_with_code(
            draft, found, page_lines=lambda: lines, is_valid_gstin=_is_valid_gstin, own_gstin=OWN
        )

    def test_a_misread_detail_that_the_page_shows_right(self) -> None:
        for detail, misread in (
            ("invoice_date", date(2026, 12, 11)),
            ("invoice_no", "SGP/2627/997"),
            ("total_amount", D("1050.00")),
            ("vendor_gstin", STRANGER),
        ):
            with self.subTest(detail):
                found = self.compared(self.draft(**{detail: misread}))
                self.assertEqual(getattr(found, detail), getattr(self.draft(), detail))
                self.assertEqual((list(found.qr_corrected), found.unconfirmed), ([detail], {}))

    def test_a_page_that_says_something_else_is_for_the_founder(self) -> None:
        for detail, code, shown in (
            ("total_amount", {"TotInvVal": 8500}, "8500.00"),
            ("invoice_no", {"DocNo": "SGP/2627/12"}, "SGP/2627/12"),
            ("invoice_date", {"DocDt": "01/11/2026"}, "01-11-2026"),
            ("vendor_gstin", {"SellerGstin": STRANGER}, STRANGER),
        ):
            with self.subTest(detail):
                found = self.compared(self.draft(), signed(**code))
                self.assertEqual(getattr(found, detail), getattr(self.draft(), detail))
                self.assertEqual((found.unconfirmed, found.qr_corrected), ({detail: shown}, {}))

    def test_a_bill_registered_a_day_before_it_was_printed(self) -> None:
        """The GST portal goes by the registered day, so Lemon does too."""
        found = self.compared(self.draft(), signed(DocDt="13/12/2026"))
        self.assertEqual((found.invoice_date, found.unconfirmed), (date(2026, 12, 13), {}))
        self.assertEqual(found.qr_corrected, {"invoice_date": "14-12-2026"})
        for changed in ({"TotInvVal": 8500}, {"DocNo": "SGP/2627/12"}, {"SellerGstin": STRANGER}):
            with self.subTest(changed):  # not surely the same bill, so the date stays open too
                other = self.compared(self.draft(), signed(DocDt="13/12/2026", **changed))
                self.assertEqual(other.invoice_date, date(2026, 12, 14))
                self.assertIn("invoice_date", other.unconfirmed)

    def test_what_was_not_read_comes_from_the_code(self) -> None:
        nothing = self.draft(invoice_no="", invoice_date=None, vendor_gstin="27AABCP33")
        found = self.compared(nothing, lines=[])
        self.assertEqual((found.invoice_no, found.vendor_gstin), ("SGP/2627/991", SUPPLIER))
        self.assertEqual((found.invoice_date, found.unconfirmed), (date(2026, 12, 14), {}))

    def test_the_same_written_differently(self) -> None:
        for changed, code in (
            ({"invoice_no": "000991"}, {"DocNo": "991"}),
            ({"invoice_no": "sgp-2627-991"}, {}),
            ({"total_amount": D("10500.00")}, {"TotInvVal": 10499.55}),
        ):
            with self.subTest(changed):
                found = self.compared(self.draft(**changed), signed(**code), lines=[])
                self.assertEqual((found.qr_corrected, found.unconfirmed), ({}, {}))
                self.assertTrue(found.qr_details)

    def test_a_file_with_several_bills(self) -> None:
        other = signed(DocNo="SGP/2627/992", TotInvVal=77)
        self.assertEqual(self.compared(self.draft(), other, signed()).unconfirmed, {})
        nobody = self.draft(invoice_no="X-1")
        self.assertEqual(self.compared(nobody, other, signed()), nobody)

    def test_who_the_bill_is_for(self) -> None:
        self.assertTrue(self.compared(self.draft()).buyer_gstin_on_bill)
        self.assertTrue(self.compared(self.draft()).company_on_bill)
        self.assertFalse(self.compared(self.draft(), signed(BuyerGstin=STRANGER)).buyer_gstin_on_bill)

    def test_a_credit_note(self) -> None:
        self.assertTrue(self.compared(self.draft(), signed(DocTyp="CRN")).is_credit_note)
        for kind in ("INV", None):  # it never turns a credit note into a purchase
            read = self.draft(is_credit_note=True)
            self.assertTrue(self.compared(read, signed(DocTyp=kind)).is_credit_note)

    def test_bills_it_says_nothing_about(self) -> None:
        for draft in (self.draft(tampered=True), self.draft(currency="USD", usd_amount=D("20"))):
            self.assertEqual(self.compared(draft, signed(DocNo="9")), draft)
        practice = signed(SellerGstin="37BZNPM9430M1KL")  # as in the government's own samples
        self.assertEqual(self.compared(self.draft(), practice), self.draft())


class TestReadingABill(unittest.TestCase):
    """The whole way of a file, with a paid reader that is wrong or never asked."""

    def read(
        self, data: bytes, mime: str, text: str = "", *, name: str = "bill", **misread: str
    ) -> tuple[PurchaseBillDraft, list[str]]:
        asked: list[str] = []
        fields = {**FIELDS, "invoice_date": "2026-12-14", **misread}

        def datalab(
            gateway: AIGateway, raw: bytes, *, mode: str, filename: str, mime_type: str
        ) -> tuple[BillReading, D]:
            asked.append(mode)
            return BillReading(fields, "\n".join(BILL), 1, D("4")), D("0.17")

        with patch.object(AIGateway, "read_bill_file", datalab):
            draft, _ = extract_and_screen_purchase_bill(
                raw_text=text, file_bytes=data, mime_type=mime, filename=name,
                brand_name="Lemon Apparel", brand_gstin=OWN, founder_chose_file=True,
            )  # fmt: skip
        return draft, asked

    def test_a_misread_photo_is_put_right_without_a_question(self) -> None:
        for name, data, mime in (
            ("photo", photo(signed()), "image/png"),
            ("scan", scanned_pdf(photo(signed()), BILL[:3]), "application/pdf"),
        ):
            with self.subTest(name):
                draft, _ = self.read(data, mime, invoice_date="2026-12-11")
                self.assertEqual(draft.invoice_date, date(2026, 12, 14))
                self.assertEqual(draft.qr_corrected, {"invoice_date": "11-12-2026"})
                self.assertEqual((draft.unconfirmed, draft.details_confirmed), ({}, True))

    def test_a_photo_that_says_something_else_than_its_code(self) -> None:
        for code, open_detail in (
            ({"TotInvVal": 8500}, {"total_amount": "8500.00"}),
            ({"DocDt": "01/11/2026"}, {"invoice_date": "01-11-2026"}),
        ):
            with self.subTest(code):
                draft, _ = self.read(photo(signed(**code)), "image/png")
                self.assertEqual((draft.unconfirmed, draft.details_confirmed), (open_detail, False))

    def test_a_reading_that_was_saved_before(self) -> None:
        old, _ = self.read(photo(signed()), "image/png")
        old = old.model_copy(
            update={"details_confirmed": False, "qr_details": {}, "invoice_no": "SGP/2627/997"}
        )
        again = look_at_saved_reading(old, photo(signed()))
        self.assertEqual((again.invoice_no, again.details_confirmed), ("SGP/2627/991", True))

    def test_a_code_never_makes_a_personal_bill_a_company_cost(self) -> None:
        for name, is_open in (("bill.png", False), ("netflix plan.png", True)):
            with self.subTest(name):
                hidden = [line for line in BILL if not line.startswith("Buyer")]
                draft, _ = self.read(
                    photo(signed(), lines=hidden), "image/png", name=name, buyer_gstin=""
                )
                self.assertEqual(draft.tax_classifier_needs_review, is_open)

    def test_without_the_code_the_same_photo_asks(self) -> None:
        draft, _ = self.read(picture_of(BILL), "image/png", invoice_date="2026-12-11")
        self.assertIn("invoice_date", draft.unconfirmed)
        self.assertEqual(draft.qr_details, {})

    def test_a_digital_bill(self) -> None:
        text = "\n".join(BILL)
        draft, asked = self.read(digital_pdf(BILL, signed()), "application/pdf", text)
        self.assertEqual((asked, draft.details_confirmed), ([], True))
        # The same bill with every amount changed, so that it still adds up. The code does not.
        amounts = {"10500.00": "12600.00", "10000.00": "12000.00", ": 250.00": ": 300.00"}
        changed = BILL
        for was, now in amounts.items():
            changed = [line.replace(was, now) for line in changed]
        draft, asked = self.read(
            digital_pdf(changed, signed()), "application/pdf", "\n".join(changed)
        )
        self.assertEqual((asked, draft.details_confirmed), ([], False))
        self.assertEqual(draft.unconfirmed, {"total_amount": "10500.00"})


class TestInTheBooks(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        day = today_is(date(2026, 12, 20))
        day.__enter__()
        self.addCleanup(day.__exit__, None, None, None)
        self.store = WorkspaceStore(Path(folder.name) / "books.db")
        self.store.update_brand_profile(
            BrandProfileUpdateRequest(brand_name="Lemon Apparel", brand_state="MH", brand_gstin=OWN)
        )
        set_workspace_store(self.store)
        self.addCleanup(set_workspace_store, None)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.client.headers["X-Lemon-CSRF"] = token

    def save(self, **changed: Any) -> dict[str, Any]:
        values: dict[str, Any] = {
            **{key: value for key, value in FIELDS.items() if key != "document_type"},
            "bill_id": "B",
            "invoice_date": date(2026, 12, 14),
            "extractor_mode": "live_datalab_fast",
            "company_on_bill": True,
            "buyer_gstin_on_bill": True,
            "qr_details": {
                "invoice_no": "SGP/2627/991",
                "invoice_date": "14-12-2026",
                "total_amount": "10500.00",
                "vendor_gstin": SUPPLIER,
            },
        }
        self.store.save_purchase_bill(
            PurchaseBillDraft(**{**values, **changed}), booking_date=date(2026, 12, 20)
        )
        items = self.client.get("/api/v1/founder/inbox").json()["items"]
        return next((i for i in items if i["action_payload"].get("bill_id") == "B"), {})

    def test_the_reason_names_the_code(self) -> None:
        self.save(details_confirmed=True, qr_corrected={"invoice_date": "11-12-2026"})
        (booked,) = self.store.get_workspace_state().verified_bills
        reason = booked.result.auto_booked_reason
        self.assertIn("QR code on the bill shows the same date, number and total", reason)
        self.assertIn("Lemon took the date from it.", reason)

    def test_one_tap_takes_what_the_code_says(self) -> None:
        for detail, coded, kept in (
            ("invoice_date", "14-12-2026", date(2026, 12, 14)),
            ("vendor_gstin", SUPPLIER, SUPPLIER),
        ):
            with self.subTest(detail):
                read = {"invoice_date": date(2026, 12, 11), "vendor_gstin": STRANGER}[detail]
                card = self.save(unconfirmed={detail: coded}, **{detail: read})
                self.assertIn(f"QR code on it says {coded}", card["plain_reason"])
                (choice,) = card["action_payload"]["choices"]
                self.assertEqual(choice["label"], f"Use {coded}")
                answer = self.client.post(
                    "/api/v1/workspace/bills/B/approve", json=choice["body"]
                )
                self.assertEqual(answer.status_code, 200, answer.text)
                (booked,) = self.store.get_workspace_state().verified_bills
                self.assertEqual(getattr(booked.draft, detail), kept)
                self.assertEqual(booked.draft.unconfirmed, {})
                self.store.delete_purchase_bill("B")

    def test_the_founder_may_say_that_the_page_is_right(self) -> None:
        self.save(unconfirmed={"total_amount": "8500.00"})
        body = {"founder_approved": True, "total_amount": "10500.00"}
        answer = self.client.post("/api/v1/workspace/bills/B/approve", json=body)
        self.assertEqual(answer.status_code, 200, answer.text)
        (booked,) = self.store.get_workspace_state().verified_bills
        self.assertEqual(booked.draft.corrected, {})

    def test_another_doubt_leaves_no_shortcut(self) -> None:
        coded = {"total_amount": "8500.00"}
        card = self.save(unconfirmed=coded, qr_details=coded)
        self.assertIn("QR code on it says ₹8,500", card["plain_reason"])
        self.assertIn("ask the supplier why the code differs", card["plain_reason"])
        self.assertFalse(card["action_payload"].get("choices"))
        card = self.save(unconfirmed={"vendor_name": ""})
        self.assertNotIn("ask the supplier", card["plain_reason"])
        card = self.save(unconfirmed={"invoice_date": "14-12-2026", "vendor_name": ""})
        self.assertFalse(card["action_payload"].get("choices"))
        (waiting,) = self.store.get_workspace_state().pending_bills
        self.assertEqual(waiting.result.safe_end_state, SafeEndState.NEEDS_REVIEW)


if __name__ == "__main__":
    unittest.main()
