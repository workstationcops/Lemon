"""Only real bills of this company, of the kind and month asked for, may enter the books."""

from __future__ import annotations

import base64
import json
import re
import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
from PIL import Image
from pydantic import ValidationError

from checks.fixed_day import hold_december_2026
from src.ai import datalab_reader
from src.ai.bill_extractor import (
    BillScreeningDecision,
    _draft_from_gemini_json,
    extract_and_screen_purchase_bill,
)
from src.ai.decisions import NoulDecision
from src.ai.gateway import AIGateway, AIGatewayResponse
from src.ai.gmail_connector import ComposioGmailClient
from src.ai.imap_connector import LocalIMAPClient
from src.api.deps import set_gmail_client, set_workspace_store
from src.api.routers.bills import _run_gmail_sync
from src.api.routers.founder import _asked_invoice_kind, _extract_gmail_search_keyword
from src.db.store import WorkspaceStore
from src.engine.purchase_bills import verify_and_book_purchase_bill
from src.ingest.document_gate import is_email_decoration, why_not_a_bill
from src.schema import (
    BrandProfileUpdateRequest,
    GmailSyncRequest,
    GmailSyncResponse,
    IMAPSyncRequest,
    PurchaseBillDraft,
    PurchaseBillSource,
    SafeEndState,
    WorkspaceBillApproveRequest,
)
from tests.test_bill_gatekeeper_decisions import _answers, _choice_answer

setUpModule = hold_december_2026

BRAND = "Lemon Apparel Pvt Ltd"
GSTIN = "27AABCL1234C1Z4"
DATALAB_KEY = "datalab-test-key"


def bill_text(number: str = "SGP/2627/991", day: str = "2026-12-14", buyer: str = GSTIN) -> str:
    return "\n".join(
        [
            "TAX INVOICE",
            "Vendor: Shree Ganesh Packaging Works",
            "Vendor GSTIN: 27AABCP3322K1ZI",
            f"Buyer GSTIN: {buyer}",
            f"Invoice No: {number}",
            f"Invoice Date: {day}",
            "HSN: 481910",
            "Description: Corrugated mailer boxes",
            "Taxable Value: 10000.00",
            "CGST: 250.00",
            "SGST: 250.00",
            "Total: 10500.00",
        ]
    )


SALE_TEXT = "\n".join(
    [
        f"{BRAND} TAX INVOICE",
        f"GSTIN: {GSTIN}",
        "Invoice No: LA/2627/12",
        "Invoice Date: 2026-12-09",
        "Bill To: Ocean Stores",
        "Buyer GSTIN: 27AABCP3322K1ZI",
        "Taxable Value: 2000.00",
        "Total: 2100.00",
    ]
)


def picture(width: int, height: int, kind: str = "PNG") -> bytes:
    out = BytesIO()
    Image.new("RGB", (width, height), "white").save(out, kind)
    return out.getvalue()


def attached(name: str, data: bytes, mime: str = "text/plain") -> dict[str, Any]:
    return {
        "attachmentId": f"att-{name}",
        "filename": name,
        "mimeType": mime,
        "base64": base64.b64encode(data).decode(),
    }


def mail(
    number: int,
    *files: dict[str, Any],
    subject: str = "Invoice",
    sender: str = "billing@vendor.example",
    words: str = "",
) -> dict[str, Any]:
    return {
        "messageId": f"msg-{number}",
        "sender": sender,
        "subject": subject,
        "snippet": words,
        "messageTimestamp": "2026-12-14T10:00:00Z",
        "attachmentList": list(files),
    }


class FakeGmail:
    """Composio with one inbox. Serves pages, like the real one."""

    def __init__(self, *mails: dict[str, Any]) -> None:
        self.mails = list(mails)
        self.downloads: list[str] = []
        self.files: dict[str, bytes] = {}
        self.queries: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/connected_accounts"):
            account = {
                "id": "ca_one",
                "status": "ACTIVE",
                "toolkit": {"slug": "gmail"},
                "data": {"email": "bills@lemon.example"},
            }
            return httpx.Response(200, json={"items": [account]})
        arguments = json.loads(request.content)["arguments"]
        if path.endswith("GMAIL_FETCH_EMAILS"):
            self.queries.append(arguments["query"])
            start = int(arguments.get("page_token") or 0)
            end = start + arguments["max_results"]
            page: dict[str, Any] = {"messages": self.mails[start:end]}
            if end < len(self.mails):
                page["nextPageToken"] = str(end)
            return httpx.Response(200, json={"successful": True, "data": page})
        if path.endswith("GMAIL_GET_ATTACHMENT"):
            name = arguments["file_name"]
            self.downloads.append(name)
            data = base64.b64encode(self.files[name]).decode()
            return httpx.Response(200, json={"successful": True, "data": {"base64": data}})
        return httpx.Response(404, json={})


def bill_fields(**changed: Any) -> dict[str, Any]:
    return {
        "document_type": "gst_purchase_invoice",
        "vendor_name": "Shree Ganesh Packaging Works",
        "vendor_gstin": "27AABCP3322K1ZI",
        "buyer_name": BRAND,
        "buyer_gstin": GSTIN,
        "invoice_no": "SGP/2627/991",
        "invoice_date": "2026-12-14",
        "hsn_or_sac": "481910",
        "description": "Corrugated mailer boxes",
        "currency": "INR",
        "taxable_value": 10000.00,
        "cgst": 250.00,
        "sgst": 250.00,
        "igst": None,
        "total_amount": 10500.00,
        "vendor_name_citations": ["/page/0/Text/1"],
        "vendor_name_meta": {"confidence": 0.9},
    } | changed


class FakeDatalab:
    """Datalab's extract address. ``balanced`` answers the second, dearer mode."""

    def __init__(
        self,
        markdown: str,
        fields: dict[str, Any] | None = None,
        *,
        balanced: dict[str, Any] | None = None,
        status: int = 200,
        quality: float = 4.8,
    ) -> None:
        fast = bill_fields() if fields is None else fields
        self.answers = {"fast": fast, "balanced": fast if balanced is None else balanced}
        self.markdown, self.status, self.quality = markdown, status, quality
        self.requests: list[httpx.Request] = []
        self.modes: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"detail": "no"})
        if request.method == "POST":
            mode = re.search(rb'name="extraction_mode"\r\n\r\n(\w+)', request.content)
            assert mode is not None
            self.modes.append(mode.group(1).decode())
            answer = {
                "success": True,
                "request_id": f"req_{len(self.modes)}_{self.modes[-1]}",
                "request_check_url": "https://evil.example/steal",
            }
            return httpx.Response(200, json=answer)
        if request.method == "DELETE":
            return httpx.Response(200, json={})
        if [sent.url for sent in self.requests].count(request.url) == 1:
            return httpx.Response(200, json={"status": "processing"})
        fields = self.answers[self.modes[-1]]
        answer = {
            "status": "complete",
            "success": True,
            "extraction_schema_json": json.dumps(fields),
            "markdown": self.markdown,
            "page_count": 1,
            "parse_quality_score": self.quality,
        }
        return httpx.Response(200, json=answer)


class IntakeCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.store = WorkspaceStore(self.folder / "books.db")
        self.store.update_brand_profile(
            BrandProfileUpdateRequest(brand_name=BRAND, brand_gstin=GSTIN, brand_state="MH")
        )
        set_workspace_store(self.store)
        self.addCleanup(set_workspace_store, None)
        self.addCleanup(set_gmail_client, None)

    def fetch(
        self, gmail: FakeGmail, gateway: AIGateway | None = None, **asked: Any
    ) -> GmailSyncResponse:
        set_gmail_client(
            ComposioGmailClient(api_key="composio-test", transport=httpx.MockTransport(gmail))
        )
        chosen = gateway or AIGateway(
            offline_mode=True,
            ledger_path=self.folder / "off.jsonl",
            env_path=self.folder / ".env.none",
        )
        with patch("src.api.routers.bills.AIGateway", return_value=chosen):
            return _run_gmail_sync(GmailSyncRequest(**({"days_back": 90} | asked)))

    def live_gateway(self, datalab: FakeDatalab | None, **answers: Any) -> AIGateway:
        env = self.folder / ".env.live"
        key = f"\nDATALAB_API_KEY={DATALAB_KEY}" if datalab else ""
        env.write_text(f"GEMINI_API_KEY=gemini-test\nUSD_TO_INR_RATE=85.00{key}", encoding="utf-8")
        body = json.dumps(
            {"answers": _answers(**answers), "usage": {"total_input_tokens": 10}}, default=str
        )
        return AIGateway(
            offline_mode=False,
            env_path=env,
            ledger_path=self.folder / "cost.jsonl",
            decisions_cache_dir=self.folder / "cache",
            decisions_ledger_path=self.folder / "decisions.jsonl",
            decisions_transport=httpx.MockTransport(lambda _r: httpx.Response(200, text=body)),
            http_transport=httpx.MockTransport(datalab) if datalab else None,
            sleep_fn=lambda _s: None,
        )

    def saved(self) -> list[str]:
        state = self.store.get_workspace_state()
        return sorted(
            bill.draft.invoice_no for bill in (*state.pending_bills, *state.verified_bills)
        )


class TestWhatEntersTheBooks(IntakeCase):
    def test_logos_banners_and_unread_photos_never_become_bills(self) -> None:
        newsletter = mail(
            1,
            attached("logo.png", picture(380, 120), "image/png"),
            attached("x.png", picture(72, 72), "image/png"),
            attached("banner.png", picture(1072, 376), "image/png"),
            subject="Your GST invoice is now easier",
        )
        photo = mail(2, attached("bill_photo.jpg", picture(940, 1256, "JPEG"), "image/jpeg"))
        gmail = FakeGmail(newsletter, photo, mail(3, attached("bill.txt", bill_text().encode())))

        result = self.fetch(gmail)

        self.assertEqual(self.saved(), ["SGP/2627/991"])
        self.assertEqual(result.imported_count, 1)
        self.assertEqual(result.pictures_left_out_count, 3)
        self.assertEqual(result.not_read_count, 1)
        self.assertEqual(result.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("AI reading is off", result.plain_english_summary)
        self.assertIn("3 logos and small pictures ignored", result.plain_english_summary)

        # The unread photo is not marked as done, so it is read once AI is on.
        scan = "\n".join(
            ["# TAX INVOICE"]
            + [
                f"| {line.split(': ', 1)[0]} | {line.split(': ', 1)[1]} |"
                for line in bill_text("SGP/2627/992").splitlines()[1:]
            ]
        )
        datalab = FakeDatalab(scan, bill_fields(invoice_no="SGP/2627/992"))
        again = self.fetch(gmail, self.live_gateway(datalab))
        self.assertEqual(again.not_read_count, 0)
        self.assertEqual(self.saved(), ["SGP/2627/991", "SGP/2627/992"])

    def test_small_picture_inside_the_email_is_not_even_downloaded(self) -> None:
        def part(name: str, mime: str, size: int, headers: list[dict[str, str]]) -> dict[str, Any]:
            return {
                "filename": name,
                "mimeType": mime,
                "headers": headers,
                "body": {"attachmentId": f"id-{name}", "size": size},
            }

        inline = [
            {"name": "Content-Disposition", "value": "inline; filename=icon.png"},
            {"name": "Content-ID", "value": "<icon>"},
        ]
        message = mail(1)
        message["attachmentList"] = [
            {"attachmentId": "id-icon.png", "filename": "icon.png", "mimeType": "image/png"},
            {"attachmentId": "id-bill.txt", "filename": "bill.txt", "mimeType": "text/plain"},
        ]
        message["payload"] = {
            "parts": [
                part("icon.png", "image/png", 700, inline),
                part("bill.txt", "text/plain", 400, []),
            ]
        }
        gmail = FakeGmail(message)
        gmail.files = {"bill.txt": bill_text().encode()}

        result = self.fetch(gmail)

        self.assertEqual(gmail.downloads, ["bill.txt"])
        self.assertEqual((result.imported_count, result.pictures_left_out_count), (1, 1))

    def test_every_page_of_the_inbox_is_read_and_a_limit_is_said_out_loud(self) -> None:
        gmail = FakeGmail(
            *(
                mail(n, attached(f"bill-{n}.txt", bill_text(f"SGP/{n}").encode()))
                for n in range(60)
            )
        )
        self.assertEqual(self.fetch(gmail).imported_count, 60)

        self.store.reset_workspace()
        limited = self.fetch(gmail, max_emails=30)
        self.assertEqual(limited.emails_scanned, 30)
        self.assertEqual(limited.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("more emails in bills@lemon.example", limited.plain_english_summary)

    def test_only_the_month_asked_for(self) -> None:
        gmail = FakeGmail(
            mail(1, attached("nov.txt", bill_text("SGP/NOV", "2026-11-20").encode())),
            mail(2, attached("dec.txt", bill_text("SGP/DEC", "2026-12-03").encode())),
        )
        result = self.fetch(gmail, days_back=1, return_period="112026")

        self.assertEqual(self.saved(), ["SGP/NOV"])
        self.assertEqual(result.other_month_count, 1)
        self.assertGreater(result.days_back, 30)
        left_out = next(item for item in result.items if item.status == "skipped_other_month")
        self.assertEqual(
            left_out.plain_english_note, "Dated 3 December 2026, so it is not from November 2026."
        )
        # It is not marked as done: asking for December later brings it in.
        self.fetch(gmail, return_period="122026")
        self.assertEqual(self.saved(), ["SGP/DEC", "SGP/NOV"])

    def test_only_the_days_asked_for(self) -> None:
        gmail = FakeGmail(
            *(
                mail(n, attached(f"{day}.txt", bill_text(f"SGP/{n}", day).encode()))
                for n, day in enumerate(("2026-11-09", "2026-11-10", "2026-11-20", "2026-11-21"))
            )
        )
        result = self.fetch(gmail, date_from="2026-11-10", date_to="2026-11-20")
        self.assertEqual(self.saved(), ["SGP/1", "SGP/2"])
        self.assertEqual(result.other_month_count, 2)
        self.assertEqual(
            (result.date_from, result.date_to), (date(2026, 11, 10), date(2026, 11, 20))
        )
        # A day early for the time zone, and ten days more for bills that were emailed late.
        self.assertIn("after:2026/11/09 before:2026/12/01 ", gmail.queries[0])
        self.assertIn("2 bills for 10 November 2026 to 20 November 2026", result.plain_english_summary)

    def test_dates_that_make_no_sense_are_refused(self) -> None:
        for wrong in (
            {"date_to": "2026-11-20"},
            {"date_from": "2026-11-20", "date_to": "2026-11-10"},
            {"date_from": "1999-01-01"},
        ):
            with self.subTest(wrong=wrong), self.assertRaises(ValidationError):
                GmailSyncRequest.model_validate(wrong)
        today = date(2026, 12, 14)
        for asked, dates in (
            ({}, None),
            ({"return_period": "022028"}, (date(2028, 2, 1), date(2028, 2, 29))),
            ({"date_from": "2026-12-01"}, (date(2026, 12, 1), today)),
            (
                {"date_from": "2026-12-01", "date_to": "2026-12-05", "return_period": "112026"},
                (date(2026, 12, 1), date(2026, 12, 5)),
            ),
        ):
            with self.subTest(asked=asked):
                self.assertEqual(IMAPSyncRequest.model_validate(asked).bill_dates(today), dates)

    def test_mail_that_holds_no_bill_is_never_downloaded(self) -> None:
        def pdf(name: str) -> dict[str, Any]:
            return {"attachmentId": f"id-{name}", "filename": name, "mimeType": "application/pdf"}

        other = (
            mail(1, pdf("AcctStatement_12.pdf"), subject="Your account statement for November"),
            mail(2, pdf("label.pdf"), subject="Your order 4411 has been shipped"),
            mail(3, pdf("lookbook.pdf"), subject="Flat 40% off, sale ends tonight"),
            mail(4, pdf("order.pdf"), subject="Enjoy your meal", sender="Zomato <no-reply@zomato.com>"),
            mail(5, {**pdf("company_logo.png"), "mimeType": "image/png"}),
        )
        shipped_with_bill = mail(
            6,
            {"attachmentId": "id-4411", "filename": "4411.txt", "mimeType": "text/plain"},
            subject="Your order 4411 has been shipped",
            words="Please find the tax invoice attached",
        )
        gmail = FakeGmail(*other, shipped_with_bill)
        gmail.files = {"4411.txt": bill_text().encode()}
        result = self.fetch(gmail)

        self.assertEqual(gmail.downloads, ["4411.txt"])
        self.assertEqual(self.saved(), ["SGP/2627/991"])
        self.assertEqual((result.filtered_out_count, result.pictures_left_out_count), (4, 1))
        notes = {item.filename: item.plain_english_note for item in result.items}
        self.assertEqual(notes["label.pdf"], "A delivery message, not a bill.")
        self.assertEqual(
            notes["AcctStatement_12.pdf"], "Bank, card and loan statements are not bills."
        )

    def test_food_and_grocery_apps_need_the_word_in_the_subject_or_file(self) -> None:
        def why(subject: str, filename: str, sender: str = "noreply@instamart.in") -> str:
            return why_not_a_bill(
                sender=sender, subject=subject, snippet="Your bill total", filename=filename
            )

        self.assertIn("personal order", why("Your Instamart order was delivered", "256_merged.pdf"))
        self.assertEqual(why("Your Instamart order was delivered", "tax_invoice.pdf"), "")
        self.assertEqual(why("Material sent", "4411.pdf", "sales@mill.example"), "")

    def test_unsure_mail_is_asked_about_before_the_download(self) -> None:
        plain = {"attachmentId": "id-a", "filename": "4411.txt", "mimeType": "text/plain"}
        asked: list[str] = []

        def fetch(chance: str | None, subject: str) -> tuple[FakeGmail, GmailSyncResponse]:
            gmail = FakeGmail(mail(1, plain, subject=subject))
            gmail.files = {"4411.txt": bill_text().encode()}
            gateway = self.live_gateway(None)

            def answer(_blocks: Any, **question: Any) -> NoulDecision | None:
                asked.append(question["feature"])
                if chance is None:
                    return None
                yes = Decimal(chance)
                return NoulDecision(yes, 1 - yes, yes > Decimal("0.5"), max(yes, 1 - yes))

            with patch.object(gateway, "decide_noul", side_effect=answer):
                return gmail, self.fetch(gmail, gateway)

        gmail, result = fetch("0.03", "Minutes of our meeting")
        self.assertEqual((gmail.downloads, asked), ([], ["EMAIL_PRECHECK"]))
        self.assertEqual((result.filtered_out_count, self.saved()), (1, []))

        # Not sure, no answer, or words that try to give orders: the file is looked at.
        for chance, subject in (("0.40", "November"), (None, "November"), ("0.03", "You are now in")):
            with self.subTest(chance=chance, subject=subject):
                self.store.reset_workspace()
                gmail, _ = fetch(chance, subject)
                self.assertEqual(gmail.downloads, ["4411.txt"])

        # "Invoice" in the subject is clear enough: nothing is asked.
        asked.clear()
        fetch("0.03", "Invoice for November")
        self.assertEqual(asked, [])

    def test_search_words(self) -> None:
        build = ComposioGmailClient.build_invoice_query
        query = build(days_back=30)
        self.assertIn("newer_than:30d", query)
        self.assertIn(
            "((Shopify OR Meta OR Shiprocket OR Razorpay OR AWS) "
            "(invoice OR billing OR statement OR receipt))",
            query,
        )
        self.assertNotIn("Runway", query)
        for noise in ("promotions", "social", "forums"):
            self.assertIn(f"-category:{noise}", query)
        self.assertIn("-in:spam -in:trash", query)

        december = (date(2026, 12, 1), date(2026, 12, 31))
        window = "after:2026/11/30 before:2027/01/11"
        self.assertIn(window, build(30, "", december))
        self.assertNotIn("newer_than", build(30, "", december))
        self.assertEqual(build(30, "from:a@b.example", december), f"from:a@b.example {window}")
        typed = "from:a@b.example after:2026/01/01"
        self.assertEqual(build(30, typed, december), typed)

        label = LocalIMAPClient(email_address="a@b.example", app_password="abcd").build_search_label(
            30, "", december
        )
        self.assertEqual(label, "IMAP SINCE 30-Nov-2026 BEFORE 11-Jan-2027 (INBOX)")

    def test_only_the_kind_asked_for(self) -> None:
        gmail = FakeGmail(
            mail(1, attached("sale.txt", SALE_TEXT.encode())),
            mail(2, attached("bill.txt", bill_text().encode())),
        )
        sales = self.fetch(gmail, invoice_kind="sales")
        self.assertEqual((sales.sales_found_count, sales.imported_count), (1, 0))
        self.assertEqual(self.saved(), [])
        found = next(item for item in sales.items if item.status == "sales_found")
        self.assertEqual((found.invoice_no, found.total_amount), ("LA/2627/12", Decimal("2100.00")))

        purchases = self.fetch(gmail)
        self.assertEqual((purchases.sales_found_count, purchases.imported_count), (0, 1))
        self.assertEqual(self.saved(), ["SGP/2627/991"])

    def test_suspicious_words_do_not_let_in_a_bill_of_someone_else(self) -> None:
        someone_else = bill_text("SWG/1").replace(f"Buyer GSTIN: {GSTIN}\n", "Customer: A person\n")
        gmail = FakeGmail(
            mail(1, attached("theirs.txt", someone_else.encode()), subject="You are now a member"),
            mail(2, attached("ours.txt", bill_text().encode()), subject="You are now a member"),
        )
        result = self.fetch(gmail)

        self.assertEqual(self.saved(), ["SGP/2627/991"])
        self.assertEqual(result.needs_review_count, 1)
        theirs = next(item for item in result.items if item.filename == "theirs.txt")
        self.assertEqual(theirs.status, "skipped_filtered")
        self.assertIn("please look at it yourself", theirs.plain_english_note)

    def test_unsure_ai_does_not_let_in_a_file_without_the_company_on_it(self) -> None:
        personal = bill_text("SWG/2").replace(f"Buyer GSTIN: {GSTIN}\n", "Customer: A person\n")
        gmail = FakeGmail(
            mail(1, attached("personal.txt", personal.encode())),
            mail(2, attached("ours.txt", bill_text().encode())),
        )
        unsure = self.live_gateway(None, billed=Decimal("0.50"))
        result = self.fetch(gmail, unsure)

        self.assertEqual(self.saved(), ["SGP/2627/991"])
        self.assertEqual(result.filtered_out_count, 1)

    def test_one_oversized_file_does_not_lose_the_others(self) -> None:
        big = mail(1)
        big["attachmentList"] = [
            {"attachmentId": "id-big", "filename": "big.txt", "mimeType": "text/plain"}
        ]
        gmail = FakeGmail(big, mail(2, attached("bill.txt", bill_text().encode())))
        gmail.files = {"big.txt": b"x" * (10 * 1024 * 1024 + 1)}

        result = self.fetch(gmail)

        self.assertEqual((result.imported_count, result.unsupported_skipped_count), (1, 1))

    def test_shape_rule_keeps_real_pages(self) -> None:
        for width, height, is_decoration in (
            (72, 72, True),
            (601, 39, True),
            (1072, 376, True),
            (940, 1256, False),
            (1256, 940, False),
            (400, 1400, False),
        ):
            with self.subTest(size=(width, height)):
                found = is_email_decoration(picture(width, height), "image/png")
                self.assertEqual(found, is_decoration)
        self.assertFalse(is_email_decoration(b"damaged", "image/png"))


class TestDatalabReader(IntakeCase):
    def read(
        self,
        datalab: FakeDatalab,
        *,
        text: str = "",
        mime: str = "image/png",
        gateway: AIGateway | None = None,
        **answers: Any,
    ) -> tuple[PurchaseBillDraft, BillScreeningDecision]:
        seen = bill_text().splitlines()  # the picture is blank, so the free reader is stood in for
        with patch("src.ingest.page_reader.read_page_lines", return_value=seen):
            return extract_and_screen_purchase_bill(
                raw_text=text,
                file_bytes=picture(940, 1256),
                mime_type=mime,
                filename="scan.png" if mime == "image/png" else "bill.pdf",
                source=PurchaseBillSource.GMAIL_SYNC,
                brand_name=BRAND,
                brand_gstin=GSTIN,
                gateway=gateway or self.live_gateway(datalab, **answers),
            )

    def ledger(self) -> list[tuple[str, Decimal]]:
        rows = [json.loads(line) for line in (self.folder / "cost.jsonl").read_text().splitlines()]
        return [(row["model"], Decimal(row["cost_inr"])) for row in rows]

    def test_a_sound_fast_reading_is_enough(self) -> None:
        datalab = FakeDatalab(bill_text())
        draft, decision = self.read(datalab)

        self.assertTrue(decision.is_relevant_gst_invoice)
        self.assertEqual(datalab.modes, ["fast"])
        self.assertEqual(
            (draft.vendor_name, draft.invoice_no, draft.invoice_date, draft.total_amount),
            (
                "Shree Ganesh Packaging Works",
                "SGP/2627/991",
                date(2026, 12, 14),
                Decimal("10500.00"),
            ),
        )
        self.assertEqual(draft.extractor_mode, "live_datalab-extract-fast")
        self.assertGreater(draft.confidence, Decimal("0.90"))
        self.assertTrue(draft.buyer_gstin_on_bill)
        self.assertEqual(self.ledger(), [("datalab-extract-fast", Decimal("0.17"))])

        sent = datalab.requests[0]
        self.assertEqual(str(sent.url), "https://www.datalab.to/api/v1/extract")
        schema = re.search(rb'name="page_schema"\r\n\r\n(.+?)\r\n--', sent.content, re.S)
        assert schema is not None
        self.assertEqual(
            set(json.loads(schema.group(1))["properties"]), set(datalab_reader.BILL_FIELDS)
        )
        self.assertTrue(all(r.headers["X-API-Key"] == DATALAB_KEY for r in datalab.requests))
        # The address in the answer is never followed, so the key cannot leak to it.
        self.assertEqual({r.url.host for r in datalab.requests}, {"www.datalab.to"})
        self.assertEqual(datalab.requests[-1].method, "DELETE")

    def test_a_number_the_free_reader_does_not_see_is_settled_by_gemini_or_asked(self) -> None:
        misread = bill_text(number="SGP/2627/997"), bill_fields(invoice_no="SGP/2627/997")
        for gemini_number, open_question in (
            ("SGP/2627/997", {}),  # two against one: it stands
            ("SGP/2627/991", {"invoice_no": "SGP/2627/991"}),
            (None, {"invoice_no": ""}),  # Gemini did not answer
        ):
            answer = AIGatewayResponse(
                text=json.dumps(bill_fields(invoice_no=gemini_number)),
                model="gemini",
                prompt_tokens=1,
                output_tokens=1,
                cost_inr=0.92,
                latency_s=1.0,
                offline=False,
            )
            asked = {"return_value": answer} if gemini_number else {"side_effect": TimeoutError()}
            with (
                self.subTest(gemini_number=gemini_number),
                patch.object(AIGateway, "complete_multimodal", **asked) as gemini,
            ):
                draft, _ = self.read(FakeDatalab(*misread))
                self.assertEqual(gemini.call_count, 1)
                self.assertEqual(draft.unconfirmed, open_question)
                self.assertEqual(draft.details_confirmed, not open_question)
                self.assertEqual(draft.invoice_no, "SGP/2627/997")
                cost = Decimal("0.92" if gemini_number else "0.17")
                self.assertGreaterEqual(draft.ai_cost_inr, cost)

    def test_no_ai_overrules_a_date_that_the_page_clearly_labels(self) -> None:
        misread = bill_text(day="2026-12-11"), bill_fields(invoice_date="2026-12-11")
        with patch.object(AIGateway, "complete_multimodal") as gemini:
            draft, _ = self.read(FakeDatalab(*misread))
        gemini.assert_not_called()
        self.assertEqual(draft.unconfirmed, {"invoice_date": "14-12-2026"})

    def test_balanced_is_asked_only_when_fast_does_not_hold_up(self) -> None:
        for problem, fast in (
            ("nothing read", {}),
            ("no supplier", bill_fields(vendor_name=None)),
            ("no number", bill_fields(invoice_no="")),
            ("no date", bill_fields(invoice_date="soon")),
            ("no amount", bill_fields(total_amount=None)),
            ("does not add up", bill_fields(cgst=25.00)),
            ("number not on the page", bill_fields(invoice_no="SGP/2627/919")),
        ):
            with self.subTest(problem=problem):
                datalab = FakeDatalab(bill_text(), fast, balanced=bill_fields())
                draft, _ = self.read(datalab)
                self.assertEqual(datalab.modes, ["fast", "balanced"])
                self.assertEqual(draft.extractor_mode, "live_datalab-extract-balanced")
                self.assertGreater(draft.confidence, Decimal("0.90"))
                self.assertEqual(
                    self.ledger()[-2:],
                    [
                        ("datalab-extract-fast", Decimal("0.17")),
                        ("datalab-extract-balanced", Decimal("0.6375")),
                    ],
                )

    def test_a_bill_neither_mode_can_prove_waits_for_the_founder(self) -> None:
        wrong = bill_fields(total_amount=15000.00)
        draft, decision = self.read(FakeDatalab(bill_text(), wrong))
        self.assertTrue(decision.is_relevant_gst_invoice)
        self.assertLessEqual(draft.confidence, Decimal("0.55"))
        poor, _ = self.read(FakeDatalab(bill_text(), quality=1.5))
        self.assertLessEqual(poor.confidence, Decimal("0.55"))

    def test_printed_round_off_and_a_dollar_bill_are_sound(self) -> None:
        rounded = bill_text().replace("Total: 10500.00", "Round Off: -0.40\nTotal: 10499.60")
        datalab = FakeDatalab(rounded, bill_fields(round_off=-0.40, total_amount=10499.60))
        draft, _ = self.read(datalab)
        self.assertEqual((datalab.modes, draft.round_off), (["fast"], Decimal("-0.40")))
        self.assertGreater(draft.confidence, Decimal("0.90"))

        page = f"Invoice SHP-1\nShopify International\nBill to: {BRAND}\nTotal due: $79.00 USD"
        dollars = {
            "document_type": "foreign_saas_invoice",
            "vendor_name": "Shopify International",
            "invoice_no": "SHP-1",
            "invoice_date": "2026-12-08",
            "currency": "USD",
            "foreign_amount": 79.00,
            "total_amount": 79.00,
        }
        datalab = FakeDatalab(page, dollars)
        draft, _ = self.read(datalab, kind=_choice_answer("foreign_saas_invoice"))
        self.assertEqual(datalab.modes, ["fast"])
        self.assertEqual((draft.currency, draft.usd_amount), ("USD", Decimal("79.00")))

    def test_what_the_decision_model_refuses_is_never_sent_to_datalab(self) -> None:
        datalab = FakeDatalab(bill_text())
        _, decision = self.read(datalab, kind=_choice_answer("marketing_or_newsletter"))
        self.assertFalse(decision.is_relevant_gst_invoice)
        self.assertEqual(datalab.requests, [])

    def test_other_papers_are_not_read_twice(self) -> None:
        theirs = bill_text(buyer="29AABCA1122K1ZZ")
        datalab = FakeDatalab(theirs, bill_fields(buyer_gstin="29AABCA1122K1ZZ"))
        _, decision = self.read(datalab)
        self.assertFalse(decision.is_relevant_gst_invoice)
        self.assertEqual(datalab.modes, ["fast"])

    def test_a_paper_that_is_no_bill_is_read_again_only_against_a_sure_decision(self) -> None:
        statement = {"document_type": "bank_or_card_statement", "vendor_name": "A Bank"}
        unsure = FakeDatalab(f"Statement for {BRAND}", statement)
        self.read(unsure, kind=_choice_answer("unclear_needs_review"))
        self.assertEqual(unsure.modes, ["fast"])

    def test_a_bill_the_fast_mode_mislabels_is_not_lost(self) -> None:
        mislabelled = bill_fields(document_type="other_non_invoice")
        datalab = FakeDatalab(bill_text(), mislabelled, balanced=bill_fields())
        draft, decision = self.read(datalab)
        self.assertEqual(datalab.modes, ["fast", "balanced"])
        self.assertTrue(decision.is_relevant_gst_invoice)
        self.assertGreater(draft.confidence, Decimal("0.90"))

    def test_a_digital_pdf_the_rules_cannot_read_goes_to_datalab_too(self) -> None:
        jumbled = (
            f"Shree Ganesh Packaging Works 27AABCP3322K1ZI for {BRAND} {GSTIN} "
            "ref SGP/2627/991 of 14.12.2026 boxes 10000.00 250.00 250.00 10500.00"
        )
        datalab = FakeDatalab("")
        draft, _ = self.read(datalab, text=jumbled, mime="application/pdf")
        self.assertEqual(datalab.modes, ["fast"])
        self.assertEqual(draft.total_amount, Decimal("10500.00"))
        self.assertGreater(draft.confidence, Decimal("0.90"))

        clear = FakeDatalab("")
        self.read(clear, text=bill_text(), mime="application/pdf")
        self.assertEqual(clear.requests, [])

    def test_ai_off_sends_nothing_and_a_refusal_falls_back_to_gemini(self) -> None:
        datalab = FakeDatalab("", status=401)
        gateway = self.live_gateway(datalab)
        gemini = AIGatewayResponse(
            text=json.dumps(bill_fields(confidence="0.80")),
            model="gemini-helium",
            prompt_tokens=1,
            output_tokens=1,
            cost_inr=0.5,
            latency_s=0.1,
            offline=False,
        )
        with patch.object(gateway, "complete_multimodal", return_value=gemini) as asked:
            draft, _ = self.read(datalab, gateway=gateway)
        self.assertEqual(asked.call_count, 1)
        self.assertEqual(draft.invoice_no, "SGP/2627/991")
        self.assertTrue(gateway.reader_failed)
        # A refused key is refused in the dearer mode as well, so that is not tried.
        self.assertEqual(len(datalab.requests), 1)

        datalab.requests.clear()
        gateway.offline_mode = True
        self.assertIsNone(
            gateway.read_bill_file(b"x", mode="fast", filename="a.jpg", mime_type="image/jpeg")
        )
        self.assertEqual(datalab.requests, [])

    def test_no_reading_once_the_monthly_budget_is_used_up(self) -> None:
        (self.folder / "cost.jsonl").write_text(
            json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "cost_inr": "99999"}) + "\n"
        )
        datalab = FakeDatalab(bill_text())
        draft, _ = self.read(datalab)
        self.assertEqual(datalab.requests, [])
        self.assertEqual(draft.extractor_mode, "gemini_error_fallback")


class TestFiguresAndCreditNotes(IntakeCase):
    def test_figure_that_is_not_on_the_page_waits_for_the_founder(self) -> None:
        payload = {
            "document_type": "gst_purchase_invoice",
            "vendor_name": "Shree Ganesh Packaging Works",
            "vendor_gstin": "27AABCP3322K1ZI",
            "invoice_no": "SGP/2627/991",
            "invoice_date": "2026-12-14",
            "taxable_value": "10000.00",
            "cgst": "250.00",
            "sgst": "250.00",
            "total_amount": "10500.00",
            "confidence": "0.99",
        }

        def confidence(**changed: str) -> Decimal:
            return _draft_from_gemini_json(
                payload | changed,
                source=PurchaseBillSource.GMAIL_SYNC,
                filename="",
                bill_id="b",
                ai_cost_inr=Decimal("0"),
                raw_excerpt="",
                source_text=bill_text().replace("10500.00", "10,500"),
            ).confidence

        self.assertEqual(confidence(), Decimal("0.99"))
        for made_up in (
            {"invoice_no": "SGP/2627/919"},
            {"vendor_gstin": "27AABCP3322K1ZX"},
            {"total_amount": "15000.00", "taxable_value": "14500.00"},
        ):
            with self.subTest(made_up=made_up):
                self.assertLessEqual(confidence(**made_up), Decimal("0.55"))

    def test_credit_note_lowers_credit_and_never_claims_it(self) -> None:
        note = bill_text("SGP/CN/7").replace("TAX INVOICE", "GST CREDIT NOTE")
        self.fetch(FakeGmail(mail(1, attached("note.txt", note.encode()))))
        state = self.store.get_workspace_state()
        bill = state.verified_bills[0].result
        self.assertTrue(bill.is_credit_note and bill.posted_to_ledger)
        self.assertEqual(bill.total_amount, Decimal("-10500.00"))
        self.assertEqual(state.verified_goods_itc, Decimal("-500.00"))
        self.assertIn("your GST credit is ₹500 lower", bill.plain_english_summary)

        # A note saved before Lemon knew this is recognised by its heading.
        older = PurchaseBillDraft(
            raw_excerpt="Navkar Mills GST CREDIT NOTE | Issued u/s 34", total_amount=Decimal("105")
        )
        self.assertEqual(
            [one.code for one in verify_and_book_purchase_bill(older).exceptions][-1],
            "SUPPLIER_CREDIT_NOTE",
        )

    def test_new_exchange_rate_recounts_the_rupees_the_form_sends_back(self) -> None:
        self.store.save_purchase_bill(
            PurchaseBillDraft(
                bill_id="usd-1",
                vendor_name="Shopify International Limited",
                invoice_no="SHP-1",
                invoice_date=date(2026, 12, 8),
                currency="USD",
                usd_amount=Decimal("79.00"),
                fx_rate=Decimal("85.00"),
                taxable_value=Decimal("6715.00"),
                total_amount=Decimal("6715.00"),
                is_rcm_hint=True,
            )
        )
        result, _state, _error = self.store.approve_or_update_bill(
            "usd-1",
            WorkspaceBillApproveRequest(
                founder_approved=True,
                fx_rate=Decimal("92.54"),
                usd_amount=Decimal("79.00"),
                taxable_value=Decimal("6715.00"),
                total_amount=Decimal("6715.00"),
            ),
        )
        assert result is not None
        self.assertEqual(result.taxable_value, Decimal("7310.66"))
        self.assertNotEqual(result.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)


class TestWhatTheFounderAsked(unittest.TestCase):
    def test_kind_and_supplier_words(self) -> None:
        for question, kind, words in (
            ("fetch all my purchase invoice from my connected mails", "purchase", ""),
            ("Fetch invoices from my Gmail from last 90 days", "purchase", ""),
            ("fetch my sales invoices for November 2026", "sales", ""),
            ("get sales and purchase invoices from gmail for this month filing", "any", ""),
            ("Fetch Shopify invoices from gmail", "purchase", "shopify"),
            ("pull december bills from Navkar Textile", "purchase", "navkar textile"),
        ):
            with self.subTest(question=question):
                self.assertEqual(_asked_invoice_kind(question.lower()), kind)
                self.assertEqual(_extract_gmail_search_keyword(question).lower(), words)


if __name__ == "__main__":
    unittest.main()
