"""Ship-readiness scenarios: foreign FX rate difference 1-click flow, chat date ranges, and AS 11 bank matching."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from checks.sandbox import sandbox
from checks.scenario_types import ScenarioOutcome
from src.ai.fx_rates import FxRateQuote
from src.ai.gmail_connector import ComposioGmailClient
from src.api.deps import set_gmail_client
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.bank_expected import expected_bank_flows
from src.engine.bank_recon import reconcile_bank_statement
from src.engine.founder_inbox import build_founder_inbox
from src.engine.purchase_bills import verify_and_book_purchase_bill
from src.schema import (
    AutonomyMode,
    BankMatchStatus,
    BankReconRequest,
    BankStatementRow,
    PurchaseBillDraft,
    SafeEndState,
    StoredPurchaseBill,
)

D = Decimal
BRAND_GSTIN = "27AABCL1234C1Z4"


def _outcome(
    feature_id: str, scenario_id: str, title: str, checks: dict[str, bool], detail: str
) -> ScenarioOutcome:
    failed = [name for name, ok in checks.items() if not ok]
    return ScenarioOutcome(
        feature_id=feature_id,
        scenario_id=scenario_id,
        title=title,
        passed=not failed,
        safe_end_state="hard_integrity_block" if failed else "auto_verified",
        books_balanced=True,
        metrics=dict(checks),
        alerts=tuple(failed),
        detail=f"Failed: {', '.join(failed)}." if failed else detail,
    )


def scenario_fx_rate_difference_and_chat_date_range() -> ScenarioOutcome:
    captured_queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v3.1/connected_accounts":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": "ca_fx_chat_1",
                            "status": "ACTIVE",
                            "toolkit": {"slug": "gmail"},
                            "data": {"email": "accounts@kora.example"},
                        }
                    ]
                },
            )
        if path == "/api/v3.1/tools/execute/GMAIL_FETCH_EMAILS":
            body = json.loads(request.content.decode("utf-8"))
            captured_queries.append(str(body.get("arguments", {}).get("query", "")))
            return httpx.Response(200, json={"successful": True, "data": {"messages": []}})
        return httpx.Response(404, json={})

    with sandbox() as folder:
        store = WorkspaceStore(Path(folder) / "fx_chat.db")
        # Autopilot settles this one with the official rate. Strict review still asks.
        store.automation.set_company_rules(autonomy_mode=AutonomyMode.STRICT)
        set_workspace_store(store)
        set_gmail_client(
            ComposioGmailClient(api_key="test_key", transport=httpx.MockTransport(handler))
        )
        try:
            draft = PurchaseBillDraft(
                bill_id="FX-SCEN-1",
                vendor_name="Anthropic PBC",
                invoice_no="ANT-SCEN-1",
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
            saved_res, ws = store.save_purchase_bill(draft, booking_date=date(2026, 12, 15))
            codes = {ex.code for ex in saved_res.exceptions}
            inbox = build_founder_inbox(ws)
            card = next(it for it in inbox.items if it.id == "bill-FX-SCEN-1")
            choices = card.action_payload["choices"]

            client = TestClient(app)
            approved_resp = client.post(
                "/api/v1/workspace/bills/FX-SCEN-1/approve",
                json=choices[0]["body"],
            )
            approved_bill = approved_resp.json().get("bill", {})

            with patch(
                "src.api.routers.founder.default_today_ist",
                return_value=date(2026, 12, 24),
            ):
                chat_resp = client.post(
                    "/api/v1/founder/assist",
                    json={"question": "Fetch bills from Gmail from 1 Oct to 15 Nov"},
                )
            chat_data = chat_resp.json().get("card_data", {})
            state = store.get_workspace_state()
        finally:
            set_gmail_client(None)
            set_workspace_store(None)

    return _outcome(
        "F04",
        "FX-CHAT-1",
        "Foreign FX rate difference resolves in 1 click and chat fetches exact date ranges",
        {
            "surfaces_fx_rate_difference_not_hard_block": (
                saved_res.safe_end_state == SafeEndState.NEEDS_REVIEW
                and "FX_RATE_DIFFERENCE" in codes
                and "BILL_ARITHMETIC_MISMATCH" not in codes
            ),
            "exposes_two_1click_rate_choices": len(choices) == 2,
            "rule34_choice_books_cleanly": (
                approved_resp.status_code == 200
                and approved_bill.get("total_amount") == "8480.00"
                and approved_bill.get("fx_rate") == "84.80"
            ),
            "chat_passes_exact_date_bounds": (
                chat_data.get("date_from") == "2026-10-01"
                and chat_data.get("date_to") == "2026-11-15"
                and bool(captured_queries)
                and "after:2026/09/30" in captured_queries[-1]
                and "before:2026/11/26" in captured_queries[-1]
            ),
            "books_balanced": state.books_balanced,
        },
        "A USD bill with a rate difference waited calmly with two 1-click choices, booked cleanly "
        "at the Rule 34(2) rate, and chat translated '1 Oct to 15 Nov' into exact Gmail bounds.",
    )


def scenario_foreign_bill_bank_fx_gain_loss() -> ScenarioOutcome:
    def _booked(bill_id: str, vendor: str, inv: str, on: date) -> StoredPurchaseBill:
        draft = PurchaseBillDraft(
            bill_id=bill_id,
            vendor_name=vendor,
            invoice_no=inv,
            invoice_date=on,
            currency="USD",
            usd_amount=D("100.00"),
            fx_rate=D("85.00"),
            fx_rate_source="ECB Daily Reference Rate (Rule 34(2) GAAP)",
            taxable_value=D("8500.00"),
            total_amount=D("8500.00"),
            founder_approved=True,
        )
        res = verify_and_book_purchase_bill(draft, brand_state="MH", brand_gstin=BRAND_GSTIN)
        return StoredPurchaseBill(bill_id=bill_id, draft=draft, result=res)

    with sandbox():
        flows = expected_bank_flows(
            first_day=date(2026, 12, 1),
            last_day=date(2026, 12, 31),
            bills=[
                _booked("FX-B1", "Shopify International", "SH-2026-01", date(2026, 12, 5)),
                _booked("FX-B2", "Anthropic PBC", "AN-2026-02", date(2026, 12, 6)),
                _booked("FX-B3", "OpenAI LLC", "OAI-2026-03", date(2026, 12, 6)),
            ],
        )
        rows = [
            BankStatementRow(
                txn_id="T-LOSS",
                txn_date=date(2026, 12, 7),
                narration="CARD DR SHOPIFY INTERNATIONAL SH-2026-01",
                debit=D("8772.00"),
            ),
            BankStatementRow(
                txn_id="T-GAIN",
                txn_date=date(2026, 12, 8),
                narration="CARD DR ANTHROPIC PBC AN-2026-02",
                debit=D("8372.50"),
            ),
            BankStatementRow(
                txn_id="T-OUT-OF-BAND",
                txn_date=date(2026, 12, 9),
                narration="CARD DR OPENAI LLC OAI-2026-03",
                debit=D("9265.00"),
            ),
        ]
        result = reconcile_bank_statement(
            BankReconRequest(opening_balance=D("50000.00"), rows=rows, expected_flows=list(flows))
        )
        by_txn = {line.txn_id: line for line in result.lines}
        tb_by_acct = {p.account: (p.dr, p.cr) for p in result.trial_balance}

    return _outcome(
        "F11",
        "BANK-FX-1",
        "Bank reconciliation matches foreign bills with AS 11 FX gain/loss and parks out-of-band debits",
        {
            "loss_and_gain_matched": (
                by_txn["T-LOSS"].status == BankMatchStatus.MATCHED_VENDOR_BILL
                and by_txn["T-LOSS"].fx_gain_loss == D("272.00")
                and by_txn["T-GAIN"].status == BankMatchStatus.MATCHED_VENDOR_BILL
                and by_txn["T-GAIN"].fx_gain_loss == D("-127.50")
            ),
            "out_of_band_left_in_suspense": (
                by_txn["T-OUT-OF-BAND"].status == BankMatchStatus.UNMATCHED_SUSPENSE
            ),
            "net_fx_gain_loss_posted": (
                result.total_fx_gain_loss_inr == D("144.50")
                and tb_by_acct.get("Foreign_Exchange_Gain_Loss") == (D("144.50"), D("0.00"))
            ),
            "books_balanced": result.books_balanced,
        },
        "Matched both a +3.2% FX loss and a -1.5% FX gain to Foreign_Exchange_Gain_Loss with "
        "a balanced Dr == Cr ledger while keeping a +9% debit safely in suspense.",
    )


def scenario_printed_rate_and_currency_change() -> ScenarioOutcome:
    """A supplier's printed rate is compared with the real one; old rupees never become a new rate."""
    rates = {"USD": D("92.54")}  # no euro rate, as when the rate service is down

    def quote(as_of: date | None = None, *, currency: str = "USD") -> FxRateQuote:
        on = as_of or date(2026, 12, 8)
        rate = rates.get(currency, D("0.00"))
        return FxRateQuote(
            rate=rate,
            requested_date=on,
            effective_date=on,
            source_label="ECB Daily Reference Rate (Rule 34(2) GAAP)" if rate else "No live rate",
            is_live_reference=rate > 0,
        )

    bill_text = (
        "Shopify International Limited\nInvoice No: SHP-2026-88412\nInvoice Date: 2026-12-08\n"
        "Currency: USD\nShopify Monthly Store Subscription\nUSD Amount: $79.00\n"
        "FX Rate: 85.00\nTaxable Value: INR 6715.00\nGrand Total: INR 6715.00\n"
    )
    with sandbox() as folder, patch("src.api.routers.bills.lookup_usd_inr_rate", side_effect=quote):
        store = WorkspaceStore(Path(folder) / "printed_rate.db")
        store.automation.set_company_rules(autonomy_mode=AutonomyMode.STRICT)
        set_workspace_store(store)
        try:
            client = TestClient(app)
            client.post(
                "/api/v1/workspace/profile",
                json={"brand_name": "Verve", "brand_gstin": BRAND_GSTIN, "brand_state": "MH"},
            )
            client.post(
                "/api/v1/bills/upload",
                files={"file": ("shopify.txt", bill_text.encode(), "text/plain")},
                data={"save_to_workspace": "true"},
            )
            items = build_founder_inbox(store.get_workspace_state()).items
            card = next(item for item in items if item.id.startswith("bill-"))
            choices = card.action_payload.get("choices") or [{"label": "", "body": {}}]
            url = f"/api/v1/workspace/bills/{card.action_payload['bill_id']}/approve"
            legal = client.post(url, json=choices[0]["body"]).json()["bill"]
            euros = client.post(
                url,
                json={
                    "founder_approved": True,
                    "currency": "EUR",
                    "usd_amount": "79.00",
                    "fx_rate": "0.00",
                    "taxable_value": legal["taxable_value"],
                    "total_amount": legal["total_amount"],
                },
            ).json()["bill"]
        finally:
            set_workspace_store(None)

    return _outcome(
        "F04",
        "FX-PRINTED-1",
        "A printed exchange rate is compared with the real one and a currency change waits for a new rate",
        {
            "both_rates_offered": (
                len(choices) == 2
                and "92.54" in choices[0]["label"]
                and "85.00" in choices[1]["label"]
            ),
            "real_rate_booked": (
                legal["safe_end_state"] == SafeEndState.AUTO_VERIFIED.value
                and legal["rcm_igst_payable"] == "1315.92"
            ),
            "currency_change_held": (
                euros["safe_end_state"] == SafeEndState.NEEDS_REVIEW.value
                and [exc["code"] for exc in euros["exceptions"]] == ["FX_RATE_NEEDED"]
            ),
        },
        "A bill printing Rs 85 a dollar was offered at the real Rs 92.54 too, booked with GST of "
        "Rs 1,315.92, and then held for a euro rate instead of reusing the dollar one.",
    )


SCENARIOS = [
    ("F04", scenario_fx_rate_difference_and_chat_date_range),
    ("F04", scenario_printed_rate_and_currency_change),
    ("F11", scenario_foreign_bill_bank_fx_gain_loss),
]
