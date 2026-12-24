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
    AutonomyMode,
    BankMatchStatus,
    BankReconRequest,
    BankStatementRow,
    FounderInboxItem,
    PurchaseBillDraft,
    PurchaseBillResult,
    PurchaseBillSource,
    SafeEndState,
    StoredPurchaseBill,
    WorkspaceBillApproveRequest,
)
from src.schemas.bills import PRINTED_FX_RATE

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
        store = WorkspaceStore(Path(tmp) / "fx_diff.db")
        store.automation.set_company_rules(autonomy_mode=AutonomyMode.STRICT)
        return store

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
            self.assertIn("official rate", choices[0]["label"])
            self.assertIn("84.80", choices[0]["label"])
            self.assertIn("rate on the bill or card", choices[1]["label"])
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


ECB = "ECB Daily Reference Rate (Rule 34(2) GAAP)"
PRINTED_RATE_BILL = """Shopify International Limited
Invoice No: SHP-2026-88412
Invoice Date: 2026-12-08
Currency: USD
Bill To: Verve Apparel Pvt. Ltd.
Shopify Monthly Store Subscription
USD Amount: $79.00
FX Rate: {rate}
Taxable Value: INR {rupees}
Grand Total: INR {rupees}
"""


class TestPrintedRateAndCurrencyChange(unittest.TestCase):
    """A printed rate is compared with the real one, and old rupees never become a new rate."""

    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = WorkspaceStore(Path(folder.name) / "fx.db")
        # Strict review asks in the same cases as before Autopilot (tests/test_autopilot.py).
        self.store.automation.set_company_rules(autonomy_mode=AutonomyMode.STRICT)
        set_workspace_store(self.store)
        self.addCleanup(set_workspace_store, None)
        self.client = TestClient(app)
        self.rates = {"USD": D("92.54"), "EUR": D("100.369")}
        looked_up = patch("src.api.routers.bills.lookup_usd_inr_rate", side_effect=self._quote)
        looked_up.start()
        self.addCleanup(looked_up.stop)
        self.client.post(
            "/api/v1/workspace/profile",
            json={"brand_name": "Verve", "brand_gstin": BRAND_GSTIN, "brand_state": "MH"},
        )

    def _quote(self, as_of: date | None = None, *, currency: str = "USD") -> FxRateQuote:
        on = as_of or date(2026, 12, 8)
        rate = self.rates.get(currency, D("0.00"))
        return FxRateQuote(
            rate=rate,
            requested_date=on,
            effective_date=on,
            source_label=ECB if rate else "No live rate",
            is_live_reference=rate > 0,
        )

    def _upload(self, rate: str, rupees: str) -> PurchaseBillResult:
        text = PRINTED_RATE_BILL.format(rate=rate, rupees=rupees)
        self.client.post(
            "/api/v1/bills/upload",
            files={"file": ("shopify.txt", text.encode(), "text/plain")},
            data={"save_to_workspace": "true"},
        )
        return self.store.get_workspace_state().pending_bills[0].result

    def _card(self, bill_id: str) -> FounderInboxItem:
        inbox = build_founder_inbox(self.store.get_workspace_state())
        return next(item for item in inbox.items if item.id == f"bill-{bill_id}")

    def _save(self, **over: object) -> None:
        fields: dict[str, object] = {
            "bill_id": "FX-1",
            "vendor_name": "Notion Labs Inc",
            "invoice_no": "NTN-1",
            "invoice_date": date(2026, 12, 8),
            "currency": "USD",
            "usd_amount": D("79.00"),
            "fx_rate": D("92.54"),
            "fx_rate_source": ECB,
            "taxable_value": D("7310.66"),
            "total_amount": D("7310.66"),
            "founder_approved": True,
        }
        self.store.save_purchase_bill(
            PurchaseBillDraft.model_validate(fields | over), booking_date=date(2026, 12, 24)
        )

    def _edit(self, **body: object) -> dict[str, str]:
        answer = self.client.post(
            "/api/v1/workspace/bills/FX-1/approve", json={"founder_approved": True, **body}
        )
        return answer.json()["bill"]

    # What Money & Tax sends after a currency change without a new rate.
    _EUROS_NO_RATE = {
        "currency": "EUR",
        "invoice_date": "2026-12-08",
        "usd_amount": "79.00",
        "fx_rate": "0.00",
        "taxable_value": "7310.66",
        "total_amount": "7310.66",
    }

    def test_printed_rate_is_compared_with_the_real_rate(self) -> None:
        bill = self._upload("85.00", "6715.00")
        self.assertEqual([e.code for e in bill.exceptions], ["FX_RATE_DIFFERENCE"])
        choices = self._card(bill.bill_id).action_payload["choices"]
        self.assertIn("92.54", choices[0]["label"])
        self.assertIn("85.00", choices[1]["label"])
        for choice, total in ((choices[0], "7310.66"), (choices[1], "6715.00")):
            answer = self.client.post(
                f"/api/v1/workspace/bills/{bill.bill_id}/approve", json=choice["body"]
            )
            self.assertEqual(answer.status_code, 200, answer.text)
            self.assertEqual(answer.json()["bill"]["total_amount"], total)

    def test_printed_rate_that_agrees_asks_no_extra_question(self) -> None:
        bill = self._upload("92.54", "7310.66")
        self.assertEqual([e.code for e in bill.exceptions], ["FOREIGN_SAAS_RCM_REQUIRED"])
        self.assertEqual(bill.fx_rate_source, ECB)

    def test_printed_rate_stays_when_no_real_rate_is_known(self) -> None:
        self.rates.clear()
        bill = self._upload("85.00", "6715.00")
        self.assertEqual(bill.fx_rate, D("85.00"))
        self.assertEqual(bill.fx_rate_source, PRINTED_FX_RATE)
        self.assertEqual([e.code for e in bill.exceptions], ["FOREIGN_SAAS_RCM_REQUIRED"])
        # The founder saw Rs 85 on the card and said yes, so that yes counts later too.
        self.rates["USD"] = D("92.54")
        answer = self.client.post(
            f"/api/v1/workspace/bills/{bill.bill_id}/approve", json={"founder_approved": True}
        )
        self.assertEqual(answer.status_code, 200, answer.text)
        self.assertEqual(answer.json()["bill"]["total_amount"], "6715.00")

    def test_a_bill_that_disagrees_with_its_own_rate_is_judged_by_its_rupees(self) -> None:
        bill = self._upload("85.00", "7100.00")
        self.assertEqual([e.code for e in bill.exceptions], ["FX_RATE_DIFFERENCE"])
        choices = self._card(bill.bill_id).action_payload["choices"]
        self.assertIn("92.54", choices[0]["label"])
        self.assertIn("89.8734", choices[1]["label"])

    def test_printed_rate_far_from_the_real_one_is_blocked(self) -> None:
        bill = self._upload("60.00", "4740.00")
        self.assertEqual(bill.safe_end_state, SafeEndState.HARD_INTEGRITY_BLOCK)

    def test_currency_change_without_a_rate_waits_for_one(self) -> None:
        self.rates.clear()
        self._save()
        bill = self._edit(**self._EUROS_NO_RATE)
        self.assertEqual(bill["safe_end_state"], "needs_review")
        self.assertEqual([e["code"] for e in bill["exceptions"]], ["FX_RATE_NEEDED"])
        self.assertEqual((bill["fx_rate"], bill["fx_rate_source"]), ("0.00", ""))
        # Saving the same form again must not turn the dollar rupees into a euro rate either.
        again = self._edit(**self._EUROS_NO_RATE | {"total_amount": "0.00", "taxable_value": "0.00"})
        self.assertEqual(again["safe_end_state"], "needs_review")
        typed = self._edit(fx_rate="100.50")
        self.assertEqual((typed["safe_end_state"], typed["total_amount"]), ("auto_verified", "7939.50"))

    def test_currency_change_looks_up_the_new_rate(self) -> None:
        blank = self._EUROS_NO_RATE | {"taxable_value": "0.00", "total_amount": "0.00"}
        for sent in (self._EUROS_NO_RATE, blank, {"currency": "EUR"}):
            with self.subTest(sent=sent):
                self._save()
                bill = self._edit(**sent)
                self.assertEqual((bill["fx_rate"], bill["total_amount"]), ("100.369", "7929.15"))
                self.assertEqual(bill["fx_rate_source"], ECB)

    def test_currency_change_never_keeps_the_old_currencys_rate(self) -> None:
        self.rates.clear()
        self._save()
        bill = self._edit(currency="EUR")
        self.assertEqual((bill["safe_end_state"], bill["fx_rate"]), ("needs_review", "0.00"))

    def test_rupee_bill_turned_into_dollars_ignores_the_old_hidden_rate(self) -> None:
        self.rates.clear()
        self._save(
            currency="INR",
            usd_amount=D("0.00"),
            fx_rate=D("85.00"),
            fx_rate_source="",
            taxable_value=D("1180.00"),
            total_amount=D("1180.00"),
        )
        bill = self._edit(currency="USD", usd_amount="100.00")
        self.assertEqual((bill["safe_end_state"], bill["fx_rate"]), ("needs_review", "0.00"))

    def test_rate_details_sent_before_the_rate_are_kept(self) -> None:
        self.rates.clear()
        self._save(fx_rate=D("0.00"), fx_rate_source="", founder_approved=False)
        self._edit(fx_rate_source="RBI Reference Rate", fx_rate_date="2026-12-07")
        bill = self._edit(fx_rate="92.00", fx_rate_source="RBI Reference Rate")
        self.assertEqual(
            (bill["fx_rate_source"], bill["fx_rate_date"]), ("RBI Reference Rate", "2026-12-07")
        )

    def test_a_typed_rupee_total_still_gives_the_rate(self) -> None:
        self.rates.clear()
        self._save(
            fx_rate=D("0.00"),
            fx_rate_source="",
            taxable_value=D("0.00"),
            total_amount=D("0.00"),
            founder_approved=False,
        )
        bill = self._edit(taxable_value="7347.00", total_amount="7347.00")
        self.assertEqual((bill["safe_end_state"], bill["fx_rate"]), ("auto_verified", "93.00"))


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
