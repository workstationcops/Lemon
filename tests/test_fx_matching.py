"""Tests for Track 2 Part A: 4dp FX precision, FX_RATE_DIFFERENCE 1-click flow, and AS 11 bank matching."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from src.ai.bill_extractor import extract_bill_fields_from_text
from src.ai.fx_rates import FxRateQuote, lookup_usd_inr_rate
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.bank_expected import expected_bank_flows
from src.engine.bank_match import assign_flows
from src.engine.bank_recon import reconcile_bank_statement
from src.engine.founder_inbox import build_founder_inbox
from src.engine.gst import format_fx_rate
from src.engine.purchase_bills import verify_and_book_purchase_bill
from src.schema import (
    BankMatchStatus,
    BankReconRequest,
    BankStatementRow,
    PurchaseBillDraft,
    PurchaseBillSource,
    SafeEndState,
    StoredPurchaseBill,
    WorkspaceBillApproveRequest,
)

D = Decimal
BRAND_GSTIN = "27AABCL1234C1Z4"


class TestFxPrecisionAndDefaults(unittest.TestCase):
    def test_format_fx_rate_keeps_2dp_or_4dp_precision(self) -> None:
        self.assertEqual(format_fx_rate(D("105.2000")), "105.20")
        self.assertEqual(format_fx_rate(D("85")), "85.00")
        self.assertEqual(format_fx_rate(D("84.4567")), "84.4567")
        self.assertEqual(format_fx_rate(D("84.4550")), "84.455")
        self.assertEqual(format_fx_rate(D("0")), "0.00")

    def test_default_fx_rate_is_zero_not_stale_85(self) -> None:
        draft = PurchaseBillDraft(currency="USD", usd_amount=D("49.00"))
        self.assertEqual(draft.fx_rate, D("0.00"))
        res = verify_and_book_purchase_bill(draft, brand_state="MH", brand_gstin=BRAND_GSTIN)
        self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
        self.assertIn("FX_RATE_NEEDED", {e.code for e in res.exceptions})

    def test_offline_and_failed_usd_lookup_return_zero(self) -> None:
        offline = lookup_usd_inr_rate(date(2026, 12, 10), offline_mode=True)
        self.assertFalse(offline.is_live_reference)
        self.assertEqual(offline.rate, D("0.00"))

        def boom(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="down")

        failed = lookup_usd_inr_rate(
            date(2026, 12, 10), transport=httpx.MockTransport(boom)
        )
        self.assertFalse(failed.is_live_reference)
        self.assertEqual(failed.rate, D("0.00"))

    def test_4dp_rate_survives_lookup_extract_and_verification(self) -> None:
        def handler(_req: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={"date": "2026-12-10", "rates": {"INR": 84.4567}},
            )

        quote = lookup_usd_inr_rate(
            date(2026, 12, 10), transport=httpx.MockTransport(handler)
        )
        self.assertTrue(quote.is_live_reference)
        self.assertEqual(quote.rate, D("84.4567"))

        raw = "\n".join(
            [
                "Vendor: OpenAI LLC",
                "Invoice No: OAI-4DP-1",
                "Invoice Date: 2026-12-10",
                "Currency: USD",
                "USD Amount: 100.00",
                "FX Rate: 84.4567",
                "Total: Rs 8445.67",
            ]
        )
        draft = extract_bill_fields_from_text(raw, source=PurchaseBillSource.PDF_DIGITAL)
        self.assertEqual(draft.fx_rate, D("84.4567"))
        self.assertEqual(draft.taxable_value, D("8445.67"))
        self.assertEqual(draft.total_amount, D("8445.67"))
        self.assertEqual(draft.fx_rate_source, "Printed on invoice")

        res = verify_and_book_purchase_bill(
            draft.model_copy(update={"founder_approved": True}),
            brand_state="MH",
            brand_gstin=BRAND_GSTIN,
        )
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(res.fx_rate, D("84.4567"))
        self.assertEqual(res.total_amount, D("8445.67"))
        self.assertEqual(res.rcm_igst_payable, D("1520.22"))

    def test_dual_currency_text_preserves_printed_inr_without_fx_rate(self) -> None:
        raw = "\n".join(
            [
                "Vendor: Stripe Inc",
                "Invoice No: STR-900",
                "Invoice Date: 2026-12-10",
                "Currency: USD",
                "USD Amount: 100.00",
                "Total: Rs 8650.00",
            ]
        )
        draft = extract_bill_fields_from_text(raw, source=PurchaseBillSource.PDF_DIGITAL)
        self.assertEqual(draft.currency, "USD")
        self.assertEqual(draft.usd_amount, D("100.00"))
        self.assertEqual(draft.fx_rate, D("0.00"))
        self.assertEqual(draft.total_amount, D("8650.00"))
        self.assertEqual(draft.taxable_value, D("8650.00"))


class TestFxRateDifferenceFlow(unittest.TestCase):
    def _make_store(self, tmp: str) -> WorkspaceStore:
        return WorkspaceStore(Path(tmp) / "fx_diff.db")

    def test_fx_rate_difference_emits_needs_review_with_two_1click_choices(self) -> None:
        draft = PurchaseBillDraft(
            bill_id="FX-DIFF-1",
            vendor_name="Anthropic PBC",
            invoice_no="ANT-100",
            invoice_date=date(2026, 12, 10),
            currency="USD",
            usd_amount=D("100.00"),
            fx_rate=D("84.80"),
            fx_rate_source="ECB Daily Reference Rate (Rule 34(2) GAAP)",
            fx_rate_date=date(2026, 12, 10),
            taxable_value=D("8650.00"),
            total_amount=D("8650.00"),
            founder_approved=False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make_store(tmp)
            res, ws = store.save_purchase_bill(draft, booking_date=date(2026, 12, 15))
            self.assertEqual(res.safe_end_state, SafeEndState.NEEDS_REVIEW)
            codes = {e.code for e in res.exceptions}
            self.assertIn("FX_RATE_DIFFERENCE", codes)
            self.assertNotIn("BILL_ARITHMETIC_MISMATCH", codes)
            self.assertNotIn("FOREIGN_SAAS_RCM_REQUIRED", codes)

            inbox = build_founder_inbox(ws)
            card = next(it for it in inbox.items if it.id == "bill-FX-DIFF-1")
            self.assertEqual(card.title, "Choose the USD rate for the Anthropic PBC bill")
            choices = card.action_payload["choices"]
            self.assertEqual(len(choices), 2)
            self.assertIn("Rule 34(2) rate", choices[0]["label"])
            self.assertIn("84.80", choices[0]["label"])
            self.assertIn("invoice / card rate", choices[1]["label"])
            self.assertIn("86.50", choices[1]["label"])

            # Choice 1: Rule 34(2) rate -> AUTO_VERIFIED at ₹8,480.00
            chosen_sys, _, _ = store.approve_or_update_bill(
                "FX-DIFF-1",
                WorkspaceBillApproveRequest(**choices[0]["body"]),
            )
            assert chosen_sys is not None
            self.assertEqual(chosen_sys.safe_end_state, SafeEndState.AUTO_VERIFIED)
            self.assertEqual(chosen_sys.total_amount, D("8480.00"))
            self.assertEqual(chosen_sys.fx_rate, D("84.80"))

            # Choice 2 on a second bill: Invoice/card rate -> AUTO_VERIFIED at ₹8,650.00
            store.save_purchase_bill(
                draft.model_copy(update={"bill_id": "FX-DIFF-2", "invoice_no": "ANT-101"}),
                booking_date=date(2026, 12, 15),
            )
            chosen_card, _, _ = store.approve_or_update_bill(
                "FX-DIFF-2",
                WorkspaceBillApproveRequest(**choices[1]["body"]),
            )
            assert chosen_card is not None
            self.assertEqual(chosen_card.safe_end_state, SafeEndState.AUTO_VERIFIED)
            self.assertEqual(chosen_card.total_amount, D("8650.00"))
            self.assertEqual(chosen_card.fx_rate, D("86.50"))

    def test_absurd_fx_variance_or_contradictory_totals_still_hard_block(self) -> None:
        absurd = PurchaseBillDraft(
            bill_id="FX-BAD-1",
            vendor_name="OpenAI LLC",
            invoice_no="OAI-BAD",
            invoice_date=date(2026, 12, 10),
            currency="USD",
            usd_amount=D("100.00"),
            fx_rate=D("85.00"),
            taxable_value=D("200.00"),
            total_amount=D("200.00"),
            founder_approved=True,
        )
        res_absurd = verify_and_book_purchase_bill(
            absurd, brand_state="MH", brand_gstin=BRAND_GSTIN
        )
        self.assertEqual(res_absurd.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("BILL_ARITHMETIC_MISMATCH", {e.code for e in res_absurd.exceptions})

        contradictory = absurd.model_copy(
            update={"taxable_value": D("8500.00"), "total_amount": D("8900.00")}
        )
        # taxable matches expected, total is +400 (within 15%): still plausible rate difference
        # Make taxable = 7900, total = 8900 -> neither matches expected nor each other
        both_bad = contradictory.model_copy(
            update={"taxable_value": D("7900.00"), "total_amount": D("8900.00")}
        )
        res_bad = verify_and_book_purchase_bill(
            both_bad, brand_state="MH", brand_gstin=BRAND_GSTIN
        )
        self.assertEqual(res_bad.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)
        self.assertIn("BILL_ARITHMETIC_MISMATCH", {e.code for e in res_bad.exceptions})

    def test_small_rupee_rounding_difference_does_not_block(self) -> None:
        draft = PurchaseBillDraft(
            bill_id="FX-RND-1",
            vendor_name="Figma Inc",
            invoice_no="FIG-1",
            invoice_date=date(2026, 12, 10),
            currency="USD",
            usd_amount=D("15.00"),
            fx_rate=D("84.3333"),
            taxable_value=D("1265.00"),
            total_amount=D("1265.50"),
            founder_approved=True,
        )
        res = verify_and_book_purchase_bill(draft, brand_state="MH", brand_gstin=BRAND_GSTIN)
        self.assertEqual(res.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertEqual(res.exceptions, ())
        self.assertTrue(any("rounded" in w.lower() for w in res.warnings))

    def test_invoice_date_change_refreshes_rule34_rate_automatically(self) -> None:
        quote_nov = FxRateQuote(
            rate=D("84.1234"),
            requested_date=date(2026, 11, 20),
            effective_date=date(2026, 11, 20),
            source_label="ECB Daily Reference Rate (Rule 34(2) GAAP)",
            is_live_reference=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = self._make_store(tmp)
            set_workspace_store(store)
            try:
                store.save_purchase_bill(
                    PurchaseBillDraft(
                        bill_id="FX-DATE-1",
                        vendor_name="Runway AI",
                        invoice_no="RW-1",
                        invoice_date=date(2026, 12, 10),
                        currency="USD",
                        usd_amount=D("100.00"),
                        fx_rate=D("85.00"),
                        fx_rate_source="ECB Daily Reference Rate (Rule 34(2) GAAP)",
                        taxable_value=D("8500.00"),
                        total_amount=D("8500.00"),
                    ),
                    booking_date=date(2026, 12, 15),
                )
                client = TestClient(app)
                with patch(
                    "src.api.routers.bills.lookup_usd_inr_rate", return_value=quote_nov
                ):
                    resp = client.post(
                        "/api/v1/workspace/bills/FX-DATE-1/approve",
                        json={
                            "founder_approved": True,
                            "invoice_date": "2026-11-20",
                            "fx_rate": "85.00",
                            "taxable_value": "8500.00",
                            "total_amount": "8500.00",
                        },
                    )
                self.assertEqual(resp.status_code, 200, resp.text)
                bill = resp.json()["bill"]
                self.assertEqual(bill["fx_rate"], "84.1234")
                self.assertEqual(bill["taxable_value"], "8412.34")
                self.assertEqual(bill["total_amount"], "8412.34")
            finally:
                set_workspace_store(None)


class TestBankReconForeignCurrencyMatching(unittest.TestCase):
    def _stored_usd_bill(self, bill_id: str, vendor: str, inv: str, usd: str, fx: str, on: date) -> StoredPurchaseBill:
        inr = (D(usd) * D(fx)).quantize(D("0.01"))
        draft = PurchaseBillDraft(
            bill_id=bill_id,
            vendor_name=vendor,
            invoice_no=inv,
            invoice_date=on,
            currency="USD",
            usd_amount=D(usd),
            fx_rate=D(fx),
            fx_rate_source="ECB Daily Reference Rate (Rule 34(2) GAAP)",
            taxable_value=inr,
            total_amount=inr,
            founder_approved=True,
        )
        res = verify_and_book_purchase_bill(draft, brand_state="MH", brand_gstin=BRAND_GSTIN)
        return StoredPurchaseBill(bill_id=bill_id, draft=draft, result=res)

    def test_fx_loss_and_fx_gain_post_balanced_as11_entries(self) -> None:
        b_loss = self._stored_usd_bill("FX-B1", "Shopify International", "SH-2026-01", "100.00", "85.00", date(2026, 12, 5))
        b_gain = self._stored_usd_bill("FX-B2", "Anthropic PBC", "AN-2026-02", "100.00", "85.00", date(2026, 12, 6))
        flows = expected_bank_flows(
            first_day=date(2026, 12, 1),
            last_day=date(2026, 12, 31),
            bills=[b_loss, b_gain],
        )
        self.assertTrue(all(f.currency == "USD" and f.foreign_amount == D("100.00") for f in flows))

        rows = [
            # +3.2% bank forex markup (8500 -> 8772, loss = +272)
            BankStatementRow(
                txn_id="T-LOSS",
                txn_date=date(2026, 12, 7),
                narration="CARD DR SHOPIFY INTERNATIONAL SH-2026-01",
                debit=D("8772.00"),
            ),
            # -1.5% favorable rate (8500 -> 8372.50, gain = -127.50)
            BankStatementRow(
                txn_id="T-GAIN",
                txn_date=date(2026, 12, 8),
                narration="CARD DR ANTHROPIC PBC AN-2026-02",
                debit=D("8372.50"),
            ),
        ]
        result = reconcile_bank_statement(
            BankReconRequest(opening_balance=D("50000.00"), rows=rows, expected_flows=list(flows))
        )
        self.assertEqual(result.safe_end_state, SafeEndState.AUTO_VERIFIED)
        self.assertTrue(result.books_balanced)
        self.assertEqual(result.unmatched_suspense_count, 0)
        self.assertEqual(result.total_fx_gain_loss_inr, D("144.50"))

        by_txn = {line.txn_id: line for line in result.lines}
        self.assertEqual(by_txn["T-LOSS"].status, BankMatchStatus.MATCHED_VENDOR_BILL)
        self.assertEqual(by_txn["T-LOSS"].fx_gain_loss, D("272.00"))
        self.assertIn("loss booked automatically", by_txn["T-LOSS"].plain_english_note)
        self.assertEqual(by_txn["T-GAIN"].status, BankMatchStatus.MATCHED_VENDOR_BILL)
        self.assertEqual(by_txn["T-GAIN"].fx_gain_loss, D("-127.50"))
        self.assertIn("gain booked automatically", by_txn["T-GAIN"].plain_english_note)

        tb_by_acct = {p.account: (p.dr, p.cr) for p in result.trial_balance}
        self.assertEqual(tb_by_acct["Vendor_Accounts_Payable"], (D("17000.00"), D("0.00")))
        # Ledger.trial_balance() nets each account: 272.00 loss - 127.50 gain = 144.50 Dr
        self.assertEqual(tb_by_acct["Foreign_Exchange_Gain_Loss"], (D("144.50"), D("0.00")))
        self.assertEqual(tb_by_acct["Bank_Account"], (D("0.00"), D("17144.50")))

    def test_fx_band_rejects_out_of_band_and_ambiguous_debits(self) -> None:
        b1 = self._stored_usd_bill("FX-A", "OpenAI LLC", "OAI-11", "100.00", "85.00", date(2026, 12, 5))
        b2 = self._stored_usd_bill("FX-B", "Vercel Inc", "VRC-22", "100.00", "85.00", date(2026, 12, 5))
        flows = expected_bank_flows(
            first_day=date(2026, 12, 1),
            last_day=date(2026, 12, 31),
            bills=[b1, b2],
        )
        rows = [
            # +8.5% outside +7% max bound
            BankStatementRow(
                txn_id="T-HIGH",
                txn_date=date(2026, 12, 6),
                narration="CARD DR OPENAI LLC OAI-11",
                debit=D("9222.50"),
            ),
            # -4.0% outside -3% min bound
            BankStatementRow(
                txn_id="T-LOW",
                txn_date=date(2026, 12, 6),
                narration="CARD DR VERCEL INC VRC-22",
                debit=D("8160.00"),
            ),
            # Ambiguous debit naming both suppliers
            BankStatementRow(
                txn_id="T-AMBIG",
                txn_date=date(2026, 12, 6),
                narration="CARD DR OPENAI LLC VERCEL INC",
                debit=D("8600.00"),
            ),
        ]
        self.assertEqual(assign_flows(rows, flows), {})


if __name__ == "__main__":
    unittest.main()
