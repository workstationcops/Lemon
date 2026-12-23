"""Ship-readiness acceptance scenario: nine months of sales without a flood of cards."""

from __future__ import annotations

import tempfile
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from tests.ship_builders import shopify_csv, shopify_order

BRAND_GSTIN = "27AABCL1234C1Z4"
INVALID_BUYER_GSTIN = "29AABCF1234C1Z9"
MONTHS = tuple(range(4, 13))
EXPECTED_RISK = Decimal("340200.00")


def _month_rows(month: int, *, state: str = "MH") -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for idx in range(1, 31):
        order_id = f"#TM-{month:02d}-{idx:02d}"
        day = f"2026-{month:02d}-{idx:02d}"
        order_state = "" if idx == 1 else "MH"
        method = (
            "Cash on Delivery"
            if idx % 5 == 0
            else "Razorpay Secure (UPI, Cards)"
        )
        notes = (
            f"GSTIN: {INVALID_BUYER_GSTIN}"
            if month == 5 and idx == 2
            else ""
        )
        rows += shopify_order(
            order_id,
            day,
            "1050.00",
            "50.00",
            state=order_state if state == "MH" else state,
            method=method,
            Notes=notes,
        )
    return rows


def _sales_cards(inbox: dict) -> list[dict]:
    return [item for item in inbox.get("items", []) if item["id"].startswith("sales-")]


def scenario_todo_months_open_problems() -> ScenarioOutcome:
    alerts: list[str] = []
    metrics: dict[str, object] = {}
    with tempfile.TemporaryDirectory() as tmp:
        store = WorkspaceStore(Path(tmp) / "todo_months_scenario.db")
        set_workspace_store(store)
        try:
            client = TestClient(app)
            headers = {
                "X-Lemon-CSRF": client.get("/api/v1/security/csrf").json()[
                    "csrf_token"
                ]
            }
            profile = client.post(
                "/api/v1/workspace/profile",
                headers=headers,
                json={
                    "brand_name": "TODO Months Brand",
                    "brand_gstin": BRAND_GSTIN,
                    "brand_state": "MH",
                    "entity_type": "private_limited",
                    "prior_fy_turnover_inr": "15000000.00",
                },
            )
            rows: list[dict[str, str]] = []
            for month in MONTHS:
                rows += _month_rows(month)
            saved = client.post(
                "/api/v1/workspace/sales/save",
                headers=headers,
                json={
                    "seller_state": "MH",
                    "shopify_csv": shopify_csv(rows),
                    "shiprocket_csv": "",
                    "razorpay_csv": "",
                    "recon_date": "2026-12-31",
                    "return_period": "122026",
                },
            )
            inbox_resp = client.get("/api/v1/founder/inbox", headers=headers)
            inbox = inbox_resp.json()
            cards = _sales_cards(inbox)
            states = [card for card in cards if card["id"].startswith("sales-state-")]
            customer = [
                card
                for card in cards
                if card["id"].startswith("sales-customer_gstin-")
            ]
            cod = [card for card in cards if card["id"].startswith("sales-cod-pending-")]
            payouts = [card for card in cards if card["id"].startswith("sales-payouts-")]
            courier = [
                card
                for card in cards
                if card["id"].startswith("sales-order_missing_shipment-")
            ]
            risk = Decimal(str(inbox.get("snapshot", {}).get("money_at_risk_inr", "0.00")))
            passed = (
                profile.status_code == 200
                and saved.status_code in (200, 422)
                and inbox_resp.status_code == 200
                and len(cards) == 13
                and len(states) == 9
                and len(customer) == 1
                and len(cod) == 1
                and len(payouts) == 1
                and len(courier) == 1
                and sorted(card["id"] for card in states)
                == sorted(f"sales-state-{month:02d}2026" for month in MONTHS)
                and customer[0]["id"] == "sales-customer_gstin-052026"
                and cod[0]["id"] == "sales-cod-pending-122026"
                and payouts[0]["id"] == "sales-payouts-122026"
                and courier[0]["id"] == "sales-order_missing_shipment-122026"
                and risk == EXPECTED_RISK
            )
            if not passed:
                alerts.append(
                    "First upload mismatch: "
                    + str(
                        {
                            "cards": len(cards),
                            "states": len(states),
                            "customer": [c["id"] for c in customer],
                            "cod": [c["id"] for c in cod],
                            "payouts": [c["id"] for c in payouts],
                            "courier": [c["id"] for c in courier],
                            "risk": str(risk),
                            "saved": saved.status_code,
                        }
                    )
                )
            metrics.update(
                {
                    "cards": len(cards),
                    "state_cards": len(states),
                    "customer_cards": len(customer),
                    "cod_cards": len(cod),
                    "payout_cards": len(payouts),
                    "courier_cards": len(courier),
                    "money_at_risk": str(risk),
                }
            )

            corrected_rows: list[dict[str, str]] = []
            for month in MONTHS:
                order_id = f"#TM-{month:02d}-01"
                corrected_rows += shopify_order(
                    order_id,
                    f"2026-{month:02d}-01",
                    "1050.00",
                    "50.00",
                    state="MH",
                )
            saved2 = client.post(
                "/api/v1/workspace/sales/save",
                headers=headers,
                json={
                    "seller_state": "MH",
                    "shopify_csv": shopify_csv(corrected_rows),
                    "shiprocket_csv": "",
                    "razorpay_csv": "",
                    "recon_date": "2026-12-31",
                    "return_period": "122026",
                },
            )
            after_resp = client.get("/api/v1/founder/inbox", headers=headers)
            after_inbox = after_resp.json()
            after_cards = _sales_cards(after_inbox)
            after_states = [
                card for card in after_cards if card["id"].startswith("sales-state-")
            ]
            after_risk = Decimal(
                str(after_inbox.get("snapshot", {}).get("money_at_risk_inr", "0.00"))
            )
            passed_after = (
                saved2.status_code in (200, 422)
                and after_resp.status_code == 200
                and len(after_cards) == 4
                and after_states == []
                and after_risk == EXPECTED_RISK
            )
            if not passed_after:
                alerts.append(
                    "Corrected states mismatch: "
                    + str(
                        {
                            "cards": len(after_cards),
                            "states": [c["id"] for c in after_states],
                            "ids": [c["id"] for c in after_cards],
                            "risk": str(after_risk),
                            "saved": saved2.status_code,
                        }
                    )
                )
            metrics.update(
                {
                    "cards_after_state_fix": len(after_cards),
                    "state_cards_after_fix": len(after_states),
                    "money_at_risk_after_fix": str(after_risk),
                }
            )
            return ScenarioOutcome(
                feature_id="F06",
                scenario_id="TODO-MONTHS",
                title="To-Do covers nine months with one card per return problem and one per money problem",
                passed=passed and passed_after,
                safe_end_state=str(inbox.get("safe_end_state", "needs_review")),
                books_balanced=True,
                metrics=metrics,
                alerts=tuple(alerts),
                detail=(
                    "Nine months (April to December 2026) with 30 orders each made 9 state cards, "
                    "1 wrong customer number card, 1 COD card, 1 payouts card and 1 courier "
                    f"records card with Rs {EXPECTED_RISK} at risk; correcting the states "
                    "removed the 9 state cards."
                    if passed and passed_after
                    else f"To-Do months scenario failed: alerts={alerts}"
                ),
            )
        finally:
            set_workspace_store(None)


SCENARIOS = [("F06", scenario_todo_months_open_problems)]
