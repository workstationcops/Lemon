"""Comprehensive unit, adversarial & API contract tests for F04 Purchase Bill Vault."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from checks.fixed_day import hold_december_2026
from src.ai.bill_extractor import extract_bill_fields_from_text, extract_purchase_bill
from src.ai.gateway import AIGateway
from src.api.main import app
from src.engine.purchase_bills import (
    reconcile_purchase_bill_batch,
    verify_and_book_purchase_bill,
)
from src.ingest.purchase_bills import extract_text_from_pdf_bytes, load_sample_purchase_bill_texts
from src.schema import (
    ExpenseCategory,
    PurchaseBillDraft,
    PurchaseBillSource,
    SafeEndState,
)

ZERO = Decimal("0.00")


def _build_minimal_pdf(lines: list[str]) -> bytes:
    """Create a valid minimal uncompressed PDF containing printable Helvetica lines."""
    escaped = []
    for i, line in enumerate(lines):
        safe = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        dy = "0" if i == 0 else "-14"
        escaped.append(f"0 {dy} Td ({safe}) Tj")
    stream_data = ("BT\n/F1 10 Tf\n50 750 Td\n" + "\n".join(escaped) + "\nET\n").encode("latin1")

    objs = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n",
        (
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>\nendobj\n"
        ),
        (
            f"4 0 obj\n<< /Length {len(stream_data)} >>\nstream\n".encode("ascii")
            + stream_data
            + b"endstream\nendobj\n"
        ),
        b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_start = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        (
            f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\n"
            f"startxref\n{xref_start}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)


setUpModule = hold_december_2026


class TestF04PurchaseBills(unittest.TestCase):
    def setUp(self) -> None:
        self._env_patch = patch.dict(os.environ, {"LEMON_OFFLINE_MODE": "1"})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

    def test_sample_pack_six_bills_exact_itc_and_balanced_books(self) -> None:
        items = load_sample_purchase_bill_texts()
        self.assertEqual(len(items), 6)

        gw = AIGateway(offline_mode=True)
        drafts = [
            extract_purchase_bill(
                raw_text=it["raw_text"],
                filename=it["filename"],
                source=PurchaseBillSource(it["source"]),
                bill_id=it["bill_id"],
                brand_gstin="27AABCL1234C1Z4",
                gateway=gw,
            )
            for it in items
        ]
        batch = reconcile_purchase_bill_batch(
            drafts,
            brand_state="MH",
            brand_gstin="27AABCL1234C1Z4",
            booking_date=date(2026, 12, 14),
        )
        self.assertEqual(batch.total_bills, 6)
        self.assertEqual(batch.auto_verified_count, 3)
        self.assertEqual(batch.needs_review_count, 3)
        self.assertEqual(batch.hard_blocked_count, 0)
        self.assertEqual(batch.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(batch.verified_goods_itc, Decimal("4000.00"))
        self.assertEqual(batch.verified_services_itc, Decimal("7830.00"))
        self.assertEqual(batch.blocked_sec_17_5_itc, Decimal("210.00"))
        self.assertEqual(batch.pending_review_itc, Decimal("1196.70"))
        self.assertEqual(batch.total_ai_cost_inr, ZERO)

        dr_sum = sum((p.dr for p in batch.trial_balance), ZERO)
        cr_sum = sum((p.cr for p in batch.trial_balance), ZERO)
        self.assertEqual(dr_sum, cr_sum)
        self.assertGreater(dr_sum, ZERO)

        # Approving Bill #6 after fixing smudged invoice number unlocks Rs 600 Goods ITC
        fixed_drafts = []
        for d in drafts:
            if d.bill_id == "BILL-06":
                fixed_drafts.append(
                    d.model_copy(
                        update={"invoice_no": "SGP/2627/089", "founder_approved": True}
                    )
                )
            elif d.bill_id in {"BILL-04", "BILL-05"}:
                fixed_drafts.append(d.model_copy(update={"founder_approved": True}))
            else:
                fixed_drafts.append(d)

        cleared = reconcile_purchase_bill_batch(
            fixed_drafts,
            brand_state="MH",
            brand_gstin="27AABCL1234C1Z4",
            booking_date=date(2026, 12, 14),
        )
        self.assertEqual(cleared.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(cleared.auto_verified_count, 6)
        self.assertEqual(cleared.verified_goods_itc, Decimal("4600.00"))
        self.assertEqual(cleared.verified_services_itc, Decimal("8426.70"))
        self.assertEqual(cleared.verified_rcm_igst_payable, Decimal("596.70"))
        self.assertEqual(cleared.blocked_sec_17_5_itc, Decimal("210.00"))
        self.assertEqual(cleared.pending_review_itc, ZERO)

        c_dr = sum((p.dr for p in cleared.trial_balance), ZERO)
        c_cr = sum((p.cr for p in cleared.trial_balance), ZERO)
        self.assertEqual(c_dr, c_cr)

    def test_founder_approval_cannot_bypass_hard_blocks_or_missing_invoice_fields(self) -> None:
        # Broken math even with founder_approved=True -> HARD_INTEGRITY_BLOCK, never posted
        broken = PurchaseBillDraft(
            bill_id="B-MATH",
            vendor_name="Broken Math Traders",
            vendor_gstin="27AABCP3322K1ZI",
            invoice_no="INV/001",
            invoice_date=date(2026, 12, 10),
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("90.00"),
            sgst=Decimal("90.00"),
            total_amount=Decimal("1000.00"),
            founder_approved=True,
        )
        res_broken = verify_and_book_purchase_bill(broken, brand_state="MH")
        self.assertEqual(res_broken.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertFalse(res_broken.posted_to_ledger)

        # Bad Mod-36 GSTIN checksum -> HARD_INTEGRITY_BLOCK
        bad_gstin = broken.model_copy(
            update={"vendor_gstin": "27AABCP3322K1Z9", "total_amount": Decimal("1180.00")}
        )
        self.assertEqual(
            verify_and_book_purchase_bill(bad_gstin, brand_state="MH").safe_end_state,
            SafeEndState.HARD_INTEGRITY_BLOCK,
        )

        # CGST != SGST -> HARD_INTEGRITY_BLOCK
        bad_split = broken.model_copy(
            update={
                "cgst": Decimal("91.00"),
                "sgst": Decimal("89.00"),
                "total_amount": Decimal("1180.00"),
            }
        )
        self.assertEqual(
            verify_and_book_purchase_bill(bad_split, brand_state="MH").safe_end_state,
            SafeEndState.HARD_INTEGRITY_BLOCK,
        )

        # Self GSTIN collision -> HARD_INTEGRITY_BLOCK
        self_bill = broken.model_copy(
            update={"vendor_gstin": "27AABCL1234C1Z4", "total_amount": Decimal("1180.00")}
        )
        res_self = verify_and_book_purchase_bill(
            self_bill, brand_state="MH", brand_gstin="27AABCL1234C1Z4"
        )
        self.assertEqual(res_self.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("SELF_INVOICE_GSTIN_MATCH", {e.code for e in res_self.exceptions})

        # Unfixed '?' invoice number -> stays NEEDS_REVIEW even with founder_approved=True
        unclear_inv = broken.model_copy(
            update={"invoice_no": "INV/00?", "total_amount": Decimal("1180.00")}
        )
        res_unclear = verify_and_book_purchase_bill(unclear_inv, brand_state="MH")
        self.assertEqual(res_unclear.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertFalse(res_unclear.posted_to_ledger)

    def test_other_state_cgst_sgst_ineligible_and_sec17_5_never_unlocks_itc(self) -> None:
        # GJ vendor charging CGST+SGST to MH brand: ineligible for MH ITC!
        other_state = PurchaseBillDraft(
            bill_id="B-GJ",
            vendor_name="Ahmedabad Hotel Supply",
            vendor_gstin="24AABCS4321D1ZZ",
            invoice_no="AHS/101",
            invoice_date=date(2026, 12, 11),
            hsn_or_sac="481910",
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("25.00"),
            sgst=Decimal("25.00"),
            total_amount=Decimal("1050.00"),
        )
        res_pending = verify_and_book_purchase_bill(other_state, brand_state="MH")
        self.assertEqual(res_pending.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertEqual(res_pending.eligible_goods_itc, ZERO)
        self.assertEqual(res_pending.blocked_itc, Decimal("50.00"))
        self.assertIn(
            "OTHER_STATE_CGST_SGST_INELIGIBLE",
            {e.code for e in res_pending.exceptions},
        )

        res_approved = verify_and_book_purchase_bill(
            other_state.model_copy(update={"founder_approved": True}),
            brand_state="MH",
        )
        self.assertEqual(res_approved.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(res_approved.eligible_goods_itc, ZERO)
        self.assertEqual(res_approved.blocked_itc, Decimal("50.00"))
        self.assertEqual(res_approved.itc_block_reason, "other_state")
        self.assertNotIn(
            "OTHER_STATE_CGST_SGST_INELIGIBLE",
            {e.code for e in res_approved.exceptions},
        )
        self.assertTrue(res_approved.posted_to_ledger)

        # Sec 17(5) food bill even when approved MUST keep eligible ITC == 0.00
        lunch = PurchaseBillDraft(
            bill_id="B-LUNCH",
            vendor_name="Cafe Delight",
            vendor_gstin="27AABCG5544H1ZM",
            invoice_no="CD/22",
            invoice_date=date(2026, 12, 11),
            hsn_or_sac="996331",
            description="Team lunch",
            taxable_value=Decimal("2000.00"),
            cgst=Decimal("50.00"),
            sgst=Decimal("50.00"),
            total_amount=Decimal("2100.00"),
            founder_approved=True,
        )
        res_lunch = verify_and_book_purchase_bill(lunch, brand_state="MH")
        self.assertEqual(res_lunch.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(res_lunch.sec_17_5_blocked)
        self.assertEqual(res_lunch.eligible_goods_itc, ZERO)
        self.assertEqual(res_lunch.eligible_services_itc, ZERO)
        self.assertEqual(res_lunch.blocked_itc, Decimal("100.00"))

    def test_duplicate_prevention_and_small_rounding_absorption(self) -> None:
        bill_a = PurchaseBillDraft(
            bill_id="B-1",
            vendor_name="Surat Looms Textile Pvt. Ltd.",
            vendor_gstin="24AABCS4321D1ZZ",
            invoice_no="SL/2627/1104",
            invoice_date=date(2026, 12, 3),
            hsn_or_sac="600622",
            taxable_value=Decimal("1000.00"),
            igst=Decimal("50.00"),
            total_amount=Decimal("1050.02"),  # Rs 0.02 rounding drift <= Rs 0.05
        )
        bill_dup = bill_a.model_copy(update={"bill_id": "B-2"})
        batch = reconcile_purchase_bill_batch([bill_a, bill_dup], brand_state="MH")
        self.assertEqual(batch.auto_verified_count, 1)
        self.assertEqual(batch.needs_review_count, 1)
        self.assertEqual(batch.verified_goods_itc, Decimal("50.00"))
        self.assertIn("DUPLICATE_PURCHASE_BILL", {e.code for e in batch.exceptions})
        tb = {p.account: (p.dr, p.cr) for p in batch.trial_balance}
        self.assertEqual(tb.get("Rounding_Off"), (Decimal("0.02"), ZERO))

    def test_digital_pdf_extraction_corrupt_pdf_and_multimodal_gateway(self) -> None:
        pdf_bytes = _build_minimal_pdf(
            [
                "Vendor: Surat Looms Textile Pvt. Ltd.",
                "Vendor GSTIN: 24AABCS4321D1ZZ",
                "Invoice No: SL/2627/5501",
                "Invoice Date: 2026-12-09",
                "HSN: 600622",
                "Description: Cotton Knit Rolls",
                "Taxable Value: 10000.00",
                "IGST: 500.00",
                "Total: 10500.00",
            ]
        )
        text, pages = extract_text_from_pdf_bytes(pdf_bytes)
        self.assertEqual(pages, 1)
        self.assertIn("24AABCS4321D1ZZ", text)
        draft = extract_bill_fields_from_text(
            text, source=PurchaseBillSource.PDF_DIGITAL, filename="surat.pdf"
        )
        self.assertEqual(draft.vendor_gstin, "24AABCS4321D1ZZ")
        self.assertEqual(draft.total_amount, Decimal("10500.00"))
        self.assertEqual(draft.ai_cost_inr, ZERO)

        # Corrupt PDF never crashes
        bad_text, bad_pages = extract_text_from_pdf_bytes(b"%PDF-corrupt-binary")
        self.assertEqual(bad_text, "")
        self.assertEqual(bad_pages, 0)

        # Offline image upload queues at 0.00 confidence with Rs 0 cost
        with tempfile.TemporaryDirectory() as tmp:
            ledger_file = Path(tmp) / "cost.jsonl"
            gw_off = AIGateway(ledger_path=ledger_file, offline_mode=True)
            img_draft = extract_purchase_bill(
                file_bytes=b"\x89PNG\r\n\x1a\nfakepng",
                mime_type="image/png",
                filename="whatsapp_bill.png",
                source=PurchaseBillSource.WHATSAPP_PHOTO,
                gateway=gw_off,
            )
            self.assertEqual(img_draft.confidence, ZERO)
            self.assertEqual(img_draft.ai_cost_inr, ZERO)

            # Live mocked Gemini multimodal call + INR cost ledger write
            gw_live = AIGateway(
                ledger_path=ledger_file,
                offline_mode=False,
                env_path=Path(tmp) / ".env.missing",
            )
            gw_live.api_key = "dummy-test-key-only"
            fake_payload = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "vendor_name": "Shree Ganesh Packaging Works",
                                            "vendor_gstin": "27AABCP3322K1ZI",
                                            "invoice_no": "SGP/2627/1200",
                                            "invoice_date": "2026-12-13",
                                            "place_of_supply": "MH",
                                            "hsn_or_sac": "481910",
                                            "description": "Corrugated Boxes",
                                            "currency": "INR",
                                            "taxable_value": "5000.00",
                                            "cgst": "125.00",
                                            "sgst": "125.00",
                                            "igst": "0.00",
                                            "total_amount": "5250.00",
                                            "confidence": "0.94",
                                        }
                                    )
                                }
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 200},
            }
            mock_resp = httpx.Response(
                200,
                json=fake_payload,
                request=httpx.Request("POST", "https://example.invalid"),
            )
            seen = ["Shree Ganesh Packaging Works", "SGP/2627/1200 dt 13-12-2026", "Total 5250.00"]
            with (
                patch("httpx.Client.post", return_value=mock_resp),
                patch("src.ingest.page_reader.read_page_lines", return_value=seen),
            ):
                live_draft = extract_purchase_bill(
                    file_bytes=b"\x89PNG\r\n\x1a\nimg",
                    mime_type="image/png",
                    filename="packaging.png",
                    source=PurchaseBillSource.WHATSAPP_PHOTO,
                    gateway=gw_live,
                )
            self.assertEqual(live_draft.extractor_mode, f"live_{gw_live.model}")
            self.assertIn("gemini", live_draft.extractor_mode)
            self.assertNotIn("2.5", live_draft.extractor_mode)
            self.assertEqual(live_draft.vendor_gstin, "27AABCP3322K1ZI")
            self.assertEqual(live_draft.confidence, Decimal("0.94"))
            self.assertGreater(live_draft.ai_cost_inr, ZERO)
            res = verify_and_book_purchase_bill(live_draft, brand_state="MH")
            self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
            self.assertEqual(res.category, ExpenseCategory.PACKAGING_GOODS)
            self.assertEqual(res.eligible_goods_itc, Decimal("250.00"))

    def test_api_upload_extract_batch_and_zero_500_guards(self) -> None:
        client = TestClient(app)

        r_samples = client.get("/api/v1/bills/samples")
        self.assertEqual(r_samples.status_code, 200)
        self.assertEqual(len(r_samples.json()["drafts"]), 6)

        # Digital PDF multipart upload -> 200 auto_verified!
        pdf_bytes = _build_minimal_pdf(
            [
                "Vendor: Surat Looms Textile Pvt. Ltd.",
                "Vendor GSTIN: 24AABCS4321D1ZZ",
                "Invoice No: SL/2627/8801",
                "Invoice Date: 2026-12-10",
                "HSN: 600622",
                "Taxable Value: 2000.00",
                "IGST: 100.00",
                "Total: 2100.00",
            ]
        )
        r_pdf = client.post(
            "/api/v1/bills/upload",
            files={"file": ("surat.pdf", pdf_bytes, "application/pdf")},
            data={"brand_state": "MH"},
        )
        self.assertEqual(r_pdf.status_code, 200)
        self.assertEqual(r_pdf.json()["eligible_goods_itc"], "100.00")

        # Disallowed file upload (.html) -> 422 hard_integrity_block, NEVER 500
        r_bad_file = client.post(
            "/api/v1/bills/upload",
            files={"file": ("evil.html", b"<script>alert(1)</script>", "text/html")},
            data={"brand_state": "MH"},
        )
        self.assertEqual(r_bad_file.status_code, 422)
        self.assertEqual(r_bad_file.json()["safe_end_state"], "hard_integrity_block")

        # Invalid base64 & overflow money -> 422, NEVER 500
        r_bad_b64 = client.post(
            "/api/v1/bills/extract",
            json={"filename": "scan.png", "mime_type": "image/png", "file_base64": "not!!valid!!b64"},
        )
        self.assertEqual(r_bad_b64.status_code, 422)

        r_overflow = client.post(
            "/api/v1/bills/verify",
            json={
                "draft": {
                    "vendor_name": "Huge",
                    "taxable_value": "1e30",
                    "total_amount": "1e30",
                }
            },
        )
        self.assertEqual(r_overflow.status_code, 422)

        # Base64 text extract returns clean result
        b64_txt = base64.b64encode(b"Vendor: Tiny\nTotal: 500.00").decode("ascii")
        r_b64_txt = client.post(
            "/api/v1/bills/extract",
            json={"filename": "tiny.txt", "mime_type": "text/plain", "file_base64": b64_txt},
        )
        self.assertEqual(r_b64_txt.status_code, 422)  # needs review for missing date/inv no

    def test_qa_audit_regressions_fx_tiny_rcm_usd_hsn_and_batch_guards(self) -> None:
        client = TestClient(app)

        # 1. FX Rate > 100,000 in pasted text must NEVER raise HTTP 500
        r_fx = client.post(
            "/api/v1/bills/extract",
            json={
                "raw_text": (
                    "Vendor: OpenAI\nInvoice No: OAI-99\nInvoice Date: 2026-12-10\n"
                    "Currency: USD\nUSD Amount: 20.00\nFX Rate: 200000.00\n"
                )
            },
        )
        self.assertEqual(r_fx.status_code, 422)
        self.assertEqual(r_fx.json()["safe_end_state"], "needs_review")

        # 2. Small approved RCM bills where 18% rounds to 0.00 must NEVER raise UnbalancedVoucherError
        tiny_rcm = PurchaseBillDraft(
            bill_id="TINY-RCM-1",
            vendor_name="OpenAI",
            invoice_no="OAI-TINY",
            invoice_date=date(2026, 12, 10),
            currency="USD",
            usd_amount=Decimal("1.00"),
            fx_rate=Decimal("0.02"),
            founder_approved=True,
        )
        r_tiny1 = client.post("/api/v1/bills/verify", json={"draft": tiny_rcm.model_dump(mode="json")})
        self.assertEqual(r_tiny1.status_code, 200)
        self.assertEqual(r_tiny1.json()["rcm_igst_payable"], "0.00")

        zero_inr_rcm = tiny_rcm.model_copy(
            update={"usd_amount": Decimal("0.01"), "fx_rate": Decimal("0.01")}
        )
        r_tiny2 = client.post(
            "/api/v1/bills/verify", json={"draft": zero_inr_rcm.model_dump(mode="json")}
        )
        self.assertEqual(r_tiny2.status_code, 422)
        self.assertEqual(r_tiny2.json()["safe_end_state"], "hard_integrity_block")

        # 3. $20.00 without explicit "Currency: USD" line -> $20 USD = Rs 1700, RCM IGST Rs 306.00
        r_usd_sym = client.post(
            "/api/v1/bills/extract",
            json={
                "raw_text": (
                    "Vendor: OpenAI\nInvoice No: OAI-1\nInvoice Date: 2026-12-10\n"
                    "FX Rate: 85.00\nTotal: $20.00\n"
                )
            },
        )
        self.assertEqual(r_usd_sym.status_code, 422)
        usd_res = r_usd_sym.json()["result"]
        self.assertEqual(usd_res["currency"], "USD")
        self.assertEqual(usd_res["usd_amount"], "20.00")
        self.assertEqual(usd_res["taxable_value"], "1700.00")
        self.assertEqual(usd_res["rcm_igst_payable"], "306.00")

        # 4. HSN 481910 beats "food" / "courier freight" keywords
        r_hsn = client.post(
            "/api/v1/bills/extract",
            json={
                "brand_state": "MH",
                "raw_text": (
                    "Vendor: EcoPack India Pvt Ltd\nVendor GSTIN: 27AABCP3322K1ZI\n"
                    "Invoice No: EP/2627/10\nInvoice Date: 2026-12-10\nHSN: 481910\n"
                    "Description: Food-grade Kraft Takeaway Cartons (Courier Freight Included)\n"
                    "Taxable Value: 10000.00\nCGST: 250.00\nSGST: 250.00\nTotal: Rs. 10,500/-\n"
                ),
            },
        )
        self.assertEqual(r_hsn.status_code, 200)
        hsn_res = r_hsn.json()
        self.assertEqual(hsn_res["category"], "packaging_goods")
        self.assertFalse(hsn_res["sec_17_5_blocked"])
        self.assertEqual(hsn_res["eligible_goods_itc"], "500.00")

        # 5. RCM multiplication overflow & zero-USD RCM broken total both hard-block
        huge_rcm = PurchaseBillDraft(
            bill_id="HUGE-RCM",
            vendor_name="OpenAI",
            invoice_no="OAI-BIG",
            invoice_date=date(2026, 12, 10),
            currency="USD",
            usd_amount=Decimal("100000000000.00"),
            fx_rate=Decimal("100000.00"),
            founder_approved=True,
        )
        self.assertEqual(
            verify_and_book_purchase_bill(huge_rcm).safe_end_state,
            SafeEndState.HARD_INTEGRITY_BLOCK,
        )

        bad_zero_usd_rcm = PurchaseBillDraft(
            bill_id="BAD-RCM-TOT",
            vendor_name="Meta Platforms Ireland Limited",
            invoice_no="MI-9",
            invoice_date=date(2026, 12, 10),
            is_rcm_hint=True,
            taxable_value=Decimal("50000.00"),
            igst=Decimal("9000.00"),
            total_amount=Decimal("99999.00"),
            founder_approved=True,
        )
        self.assertEqual(
            verify_and_book_purchase_bill(bad_zero_usd_rcm).safe_end_state,
            SafeEndState.HARD_INTEGRITY_BLOCK,
        )

        # 6. blocked_sec_17_5_itc ignores OTHER_STATE_CGST & unposted/hard-blocked bills;
        #    also corrected replacement bill after hard-blocked bill is NOT rejected as duplicate.
        other_state = PurchaseBillDraft(
            bill_id="OS-1",
            vendor_name="GJ Supplier",
            vendor_gstin="24AABCS4321D1ZZ",
            invoice_no="GJ/1",
            invoice_date=date(2026, 12, 10),
            hsn_or_sac="481910",
            taxable_value=Decimal("1000.00"),
            cgst=Decimal("25.00"),
            sgst=Decimal("25.00"),
            total_amount=Decimal("1050.00"),
        )
        broken_first = PurchaseBillDraft(
            bill_id="BRK-1",
            vendor_name="Surat Looms Textile Pvt. Ltd.",
            vendor_gstin="24AABCS4321D1ZZ",
            invoice_no="SL/FIX",
            invoice_date=date(2026, 12, 10),
            hsn_or_sac="600622",
            taxable_value=Decimal("1000.00"),
            igst=Decimal("50.00"),
            total_amount=Decimal("900.00"),
        )
        fixed_second = broken_first.model_copy(
            update={"bill_id": "FXD-2", "total_amount": Decimal("1050.00")}
        )
        b_res = reconcile_purchase_bill_batch(
            [other_state, broken_first, fixed_second], brand_state="MH"
        )
        self.assertEqual(b_res.blocked_sec_17_5_itc, ZERO)
        self.assertEqual(b_res.verified_goods_itc, Decimal("50.00"))
        self.assertEqual(b_res.auto_verified_count, 1)

        # 7. Pass-2 QA regressions:
        #    (a) Offline photo category_hint=OTHER_OVERHEAD edited to "Spice Garden Restaurant"
        #        MUST still trigger SEC_17_5 block and keep eligible ITC == 0.00!
        photo_edited_lunch = PurchaseBillDraft(
            bill_id="IMG-LUNCH",
            source=PurchaseBillSource.WHATSAPP_PHOTO,
            vendor_name="Spice Garden Restaurant",
            vendor_gstin="27AABCG5544H1ZM",
            invoice_no="SG/55",
            invoice_date=date(2026, 12, 12),
            category_hint=ExpenseCategory.OTHER_OVERHEAD,
            taxable_value=Decimal("2000.00"),
            cgst=Decimal("50.00"),
            sgst=Decimal("50.00"),
            total_amount=Decimal("2100.00"),
            founder_approved=True,
        )
        r_photo_lunch = reconcile_purchase_bill_batch([photo_edited_lunch], brand_state="MH")
        self.assertEqual(r_photo_lunch.verified_services_itc, ZERO)
        self.assertEqual(r_photo_lunch.verified_goods_itc, ZERO)
        self.assertEqual(r_photo_lunch.blocked_sec_17_5_itc, Decimal("100.00"))
        self.assertTrue(r_photo_lunch.bills[0].sec_17_5_blocked)

        #    (b) Explicit Currency: INR must NOT become USD when "$100" appears only in description
        r_inr_desc = client.post(
            "/api/v1/bills/extract",
            json={
                "brand_state": "MH",
                "raw_text": (
                    "Vendor: Local Stationery Works\n"
                    "Invoice No: LSW/12\nInvoice Date: 2026-12-12\nCurrency: INR\n"
                    "Description: Packaging Boxes (valued at $100)\n"
                    "Taxable Value: 5000.00\nTotal: 5000.00\n"
                ),
            },
        )
        self.assertEqual(r_inr_desc.status_code, 422)
        inr_res = r_inr_desc.json()["result"]
        self.assertEqual(inr_res["currency"], "INR")
        self.assertEqual(inr_res["usd_amount"], "0.00")
        self.assertFalse(inr_res["is_rcm"])

        #    (c) Total: $20.00 must win over "($10 promo applied)" inside Description
        r_usd_promo = client.post(
            "/api/v1/bills/extract",
            json={
                "brand_state": "MH",
                "raw_text": (
                    "Vendor: OpenAI\nInvoice No: OAI-PROMO-2\nInvoice Date: 2026-12-12\n"
                    "Description: ChatGPT Plus ($10 promo applied)\nFX Rate: 85.00\nTotal: $20.00\n"
                ),
            },
        )
        self.assertEqual(r_usd_promo.status_code, 422)
        promo_res = r_usd_promo.json()["result"]
        self.assertEqual(promo_res["currency"], "USD")
        self.assertEqual(promo_res["usd_amount"], "20.00")
        self.assertEqual(promo_res["taxable_value"], "1700.00")
        self.assertEqual(promo_res["rcm_igst_payable"], "306.00")

    def test_rule34_fx_lookup_and_bill_refresh_endpoint(self) -> None:
        from src.ai.fx_rates import FxRateQuote, lookup_usd_inr_rate
        from src.api.main import set_workspace_store
        from src.db.store import WorkspaceStore

        # 1. Weekend date (Sunday Nov 15, 2026) -> prior business day (Friday Nov 13, 2026)
        def frankfurter_handler(request: httpx.Request) -> httpx.Response:
            self.assertIn("api.frankfurter.dev/v1/2026-11-15", str(request.url))
            return httpx.Response(
                200,
                json={"amount": 1.0, "base": "USD", "date": "2026-11-13", "rates": {"INR": 94.25}},
            )

        q1 = lookup_usd_inr_rate(
            date(2026, 11, 15), transport=httpx.MockTransport(frankfurter_handler)
        )
        self.assertTrue(q1.is_live_reference)
        self.assertEqual(q1.rate, Decimal("94.25"))
        self.assertEqual(q1.requested_date, date(2026, 11, 15))
        self.assertEqual(q1.effective_date, date(2026, 11, 13))
        self.assertIn("Rule 34(2)", q1.source_label)

        # 2. Primary 500 -> secondary jsDelivr fallback
        def fallback_handler(request: httpx.Request) -> httpx.Response:
            if "frankfurter.dev" in str(request.url):
                return httpx.Response(500, text="upstream down")
            return httpx.Response(
                200,
                json={"date": "2026-11-18", "usd": {"inr": 93.3261}},
            )

        q2 = lookup_usd_inr_rate(
            date(2026, 11, 18), transport=httpx.MockTransport(fallback_handler)
        )
        self.assertTrue(q2.is_live_reference)
        self.assertEqual(q2.rate, Decimal("93.3261"))
        self.assertEqual(q2.effective_date, date(2026, 11, 18))

        # 3. Offline mode returns explicit zero rate (no stale 85.00 placeholder)
        q_off = lookup_usd_inr_rate(date(2026, 11, 18), offline_mode=True)
        self.assertFalse(q_off.is_live_reference)
        self.assertEqual(q_off.rate, Decimal("0.00"))

        # 4. API GET /api/v1/fx/usd-inr & POST /api/v1/workspace/bills/{id}/refresh-fx
        fake_quote = FxRateQuote(
            rate=Decimal("94.25"),
            requested_date=date(2026, 11, 15),
            effective_date=date(2026, 11, 13),
            source_label="ECB Daily Reference Rate (Rule 34(2) GAAP)",
            is_live_reference=True,
        )
        with tempfile.TemporaryDirectory() as td:
            store = WorkspaceStore(Path(td) / "fx_test.db")
            set_workspace_store(store)
            try:
                draft = PurchaseBillDraft(
                    bill_id="GMAIL-RUNWAY-FX",
                    source=PurchaseBillSource.GMAIL_SYNC,
                    filename="Invoice-I7V7IKMP-0016.pdf",
                    vendor_name="Runway AI, Inc.",
                    invoice_no="I7V7IKMP-0016",
                    invoice_date=date(2026, 11, 15),
                    description="Runway Unlimited Plan",
                    currency="USD",
                    usd_amount=Decimal("15.00"),
                    fx_rate=Decimal("85.00"),
                    taxable_value=Decimal("1275.00"),
                    total_amount=Decimal("1275.00"),
                    confidence=Decimal("0.98"),
                    founder_approved=False,
                )
                store.save_purchase_bill(draft, actor="test")

                api = TestClient(app)
                with patch("src.api.routers.bills.lookup_usd_inr_rate", return_value=fake_quote):
                    r_fx = api.get("/api/v1/fx/usd-inr", params={"as_of": "2026-11-15"})
                    self.assertEqual(r_fx.status_code, 200)
                    fx_body = r_fx.json()
                    self.assertEqual(fx_body["rate"], "94.25")
                    self.assertEqual(fx_body["effective_date"], "2026-11-13")
                    self.assertTrue(fx_body["is_live_reference"])

                    r_ref = api.post("/api/v1/workspace/bills/GMAIL-RUNWAY-FX/refresh-fx")
                    self.assertEqual(r_ref.status_code, 200)
                    ref_body = r_ref.json()
                    self.assertEqual(ref_body["bill"]["fx_rate"], "94.25")
                    self.assertEqual(ref_body["bill"]["taxable_value"], "1413.75")
                    self.assertEqual(ref_body["bill"]["rcm_igst_payable"], "254.48")
                    self.assertEqual(ref_body["bill"]["fx_rate_source"], fake_quote.source_label)
                    self.assertFalse(ref_body["bill"]["founder_approved"])
                    self.assertEqual(ref_body["safe_end_state"], "needs_review")

                r_inbox = api.get("/api/v1/founder/inbox")
                self.assertEqual(r_inbox.status_code, 200)
                runway_items = [
                    it
                    for it in r_inbox.json()["items"]
                    if it["action_payload"].get("bill_id") == "GMAIL-RUNWAY-FX"
                ]
                self.assertEqual(len(runway_items), 1)
                self.assertIn("94.25", runway_items[0]["plain_reason"])
                self.assertIn("Rule 34(2)", runway_items[0]["ca_technical_details"])
                self.assertEqual(
                    runway_items[0]["action_payload"]["fx_rate_source"],
                    fake_quote.source_label,
                )
            finally:
                set_workspace_store(None)


if __name__ == "__main__":
    unittest.main()
