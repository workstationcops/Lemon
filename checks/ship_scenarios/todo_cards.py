"""Ship-readiness acceptance scenario: one clear To-Do card per problem kind."""

from __future__ import annotations

import csv
import io
import json
import tempfile
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.gst import validate_gstin
from src.schema import ReconciliationException, SafeEndState, TriageBucket

BRAND_GSTIN = "27AABCL1234C1Z4"
SHOPIFY_COLS = [
    "Name",
    "Email",
    "Financial Status",
    "Created at",
    "Fulfillment Status",
    "Currency",
    "Subtotal",
    "Shipping",
    "Taxes",
    "Total",
    "Discount Amount",
    "Shipping Province",
    "Billing Province",
    "Shipping Country",
    "Billing Country",
    "Payment Method",
    "Refunded Amount",
    "Notes",
    "HSN",
    "Lineitem quantity",
    "Lineitem name",
    "Lineitem price",
    "Lineitem sku",
    "Lineitem discount",
]
SHIP_COLS = [
    "Channel Order ID",
    "AWB Code",
    "Courier Company",
    "Status",
    "Payment Mode",
    "Order Total",
    "COD Amount",
    "Remitted Amount",
    "Remittance UTR",
    "Remittance Date",
    "Forward Freight",
    "RTO Freight",
    "Weight Discrepancy",
    "Shipped Date",
    "RTO Delivered Date",
]
RAZORPAY_COLS = [
    "entity_id",
    "type",
    "debit",
    "credit",
    "amount",
    "currency",
    "fee",
    "tax",
    "settled",
    "created_at",
    "settled_at",
    "settlement_id",
    "description",
    "notes",
    "payment_id",
    "settlement_utr",
    "order_id",
    "order_receipt",
    "method",
]


def _csv(columns: list[str], rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({col: row.get(col, "") for col in columns})
    return buf.getvalue()


def _mk_gstin() -> str:
    for last in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        candidate = f"27AABCP3322K1Z{last}"
        if validate_gstin(candidate).valid:
            return candidate
    raise RuntimeError("Could not build GSTIN")


def _order_rows(
    name: str, *, state: str = "MH", notes: str = "", hsn: str = "610910"
) -> dict[str, str]:
    return {
        "Name": name,
        "Email": "buyer@example.com",
        "Financial Status": "paid",
        "Created at": "2026-12-05 11:00:00 +0530",
        "Fulfillment Status": "fulfilled",
        "Currency": "INR",
        "Subtotal": "1050.00",
        "Shipping": "0.00",
        "Taxes": "50.00",
        "Total": "1050.00",
        "Discount Amount": "0.00",
        "Shipping Province": state,
        "Billing Province": state,
        "Shipping Country": "IN",
        "Billing Country": "IN",
        "Payment Method": "Razorpay Secure (UPI, Cards)",
        "Refunded Amount": "0.00",
        "Notes": notes,
        "HSN": hsn,
        "Lineitem quantity": "1",
        "Lineitem name": "Cotton Tee",
        "Lineitem price": "1050.00",
        "Lineitem sku": "TEE-1",
        "Lineitem discount": "0.00",
    }


def _gstr2b_json() -> str:
    return json.dumps(
        {
            "chksum": "x",
            "data": {
                "gstin": BRAND_GSTIN,
                "rtnprd": "122026",
                "version": "1.0",
                "gendt": "14-01-2027",
                "docdata": {
                    "b2b": [
                        {
                            "ctin": _mk_gstin(),
                            "trdnm": "Late Filer Pvt Ltd",
                            "inv": [
                                {
                                    "inum": "LF/55",
                                    "dt": "20-10-2026",
                                    "pos": "27",
                                    "rev": "N",
                                    "itcavl": "Y",
                                    "txval": "100000.00",
                                    "igst": "0.00",
                                    "cgst": "2500.00",
                                    "sgst": "2500.00",
                                    "cess": "0.00",
                                    "val": "105000.00",
                                }
                            ],
                        }
                    ]
                },
            },
        }
    )


def scenario_todo_cards_one_per_kind() -> ScenarioOutcome:
    alerts: list[str] = []
    metrics: dict[str, object] = {}
    with tempfile.TemporaryDirectory() as tmp:
        store = WorkspaceStore(Path(tmp) / "todo_cards_scenario.db")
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
                    "brand_name": "TODO Scenario Brand",
                    "brand_gstin": BRAND_GSTIN,
                    "brand_state": "MH",
                    "entity_type": "private_limited",
                    "prior_fy_turnover_inr": "15000000.00",
                },
            )
            shop_rows = [
                _order_rows("#TODO-1", state=""),
                _order_rows("#TODO-2", state=""),
                _order_rows("#TODO-3", state=""),
                _order_rows(
                    "#TODO-4", notes="GSTIN: 27AABCL1234C1Z5"
                ),
            ]
            ship_rows = [
                {
                    "Channel Order ID": f"#TODO-{idx}",
                    "AWB Code": f"AWBTODO{idx}",
                    "Courier Company": "Delhivery",
                    "Status": "Delivered",
                    "Payment Mode": "Prepaid",
                    "Order Total": "1050.00",
                    "COD Amount": "0.00",
                    "Remitted Amount": "0.00",
                    "Forward Freight": "0.00",
                    "RTO Freight": "0.00",
                    "Weight Discrepancy": "0.00",
                    "Shipped Date": "2026-12-05",
                }
                for idx in range(1, 5)
            ]
            rzp_rows = [
                {
                    "entity_id": f"pay_TODO{idx}",
                    "type": "payment",
                    "debit": "0.00",
                    "credit": "1050.00",
                    "amount": "1050.00",
                    "currency": "INR",
                    "fee": "0.00",
                    "tax": "0.00",
                    "settled": "1",
                    "settled_at": "2026-12-20",
                    "settlement_utr": f"UTRTODO{idx}",
                    "order_receipt": f"#TODO-{idx}",
                    "method": "upi",
                }
                for idx in range(1, 5)
            ]
            sales_resp = client.post(
                "/api/v1/workspace/sales/save",
                headers=headers,
                json={
                    "seller_state": "MH",
                    "shopify_csv": _csv(SHOPIFY_COLS, shop_rows),
                    "shiprocket_csv": _csv(SHIP_COLS, ship_rows),
                    "razorpay_csv": _csv(RAZORPAY_COLS, rzp_rows),
                    "recon_date": "2026-12-31",
                    "return_period": "122026",
                },
            )
            bill_resp = client.post(
                "/api/v1/workspace/bills/save",
                headers=headers,
                json={
                    "draft": {
                        "bill_id": "OCT-LF-55",
                        "source": "pdf_digital",
                        "vendor_name": "Late Filer Pvt Ltd",
                        "vendor_gstin": _mk_gstin(),
                        "invoice_no": "LF/55",
                        "invoice_date": "2026-10-20",
                        "hsn_or_sac": "610910",
                        "description": "Cotton fabric",
                        "taxable_value": "100000.00",
                        "cgst": "2500.00",
                        "sgst": "2500.00",
                        "igst": "0.00",
                        "total_amount": "105000.00",
                        "confidence": "0.98",
                        "founder_approved": True,
                    },
                    "booking_date": "2026-10-20",
                    "return_period": "102026",
                },
            )
            g2b_resp = client.post(
                "/api/v1/workspace/gstr2b/save",
                headers=headers,
                json={
                    "brand_state": "MH",
                    "brand_gstin": BRAND_GSTIN,
                    "gstr2b_json": _gstr2b_json(),
                },
            )
            marketplace_problems = (
                ReconciliationException(
                    source="marketplace_sales",
                    code="MARKETPLACE_RATE_UNCLEAR",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=Decimal("1050.00"),
                    narration=(
                        "Amazon invoice A-1 has an unclear GST rate, so it is not in "
                        "the return yet."
                    ),
                    metadata={"period": "122026", "invoice_number": "A-1"},
                ),
                ReconciliationException(
                    source="marketplace_sales",
                    code="MARKETPLACE_BUYER_GSTIN_INVALID",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=Decimal("1000.00"),
                    narration=(
                        "Amazon invoice A-2 has a customer GST number that is not valid."
                    ),
                    metadata={"period": "122026", "invoice_number": "A-2"},
                ),
                ReconciliationException(
                    source="marketplace_sales",
                    code="MARKETPLACE_BUYER_GSTIN_INVALID",
                    severity=SafeEndState.NEEDS_REVIEW,
                    bucket=TriageBucket.C,
                    amount_diff=Decimal("500.00"),
                    narration=(
                        "Amazon invoice A-3 has a customer GST number that is not valid."
                    ),
                    metadata={"period": "122026", "invoice_number": "A-3"},
                ),
            )
            store.save_marketplace_sales_run(
                channel="amazon_in",
                return_period="122026",
                summary=None,
                outward_lines=(),
                gst_problems=marketplace_problems,
                invoices_total=5,
                invoices_included=2,
                actor="scenario",
            )
            inbox_resp = client.get("/api/v1/founder/inbox", headers=headers)
            inbox = inbox_resp.json()
            items = {item["id"]: item for item in inbox.get("items", [])}
            state_card = items.get("sales-state-122026", {})
            gstin_card = items.get("sales-customer_gstin-122026", {})
            late_card = items.get("late-credit-OCT-LF-55-122026", {})
            rate_card = items.get("marketplace-marketplace_rate_unclear-122026", {})
            buyer_card = items.get(
                "marketplace-marketplace_buyer_gstin_invalid-122026", {}
            )
            passed = (
                profile.status_code == 200
                and sales_resp.status_code in (200, 422)
                and bill_resp.status_code == 200
                and g2b_resp.status_code in (200, 422)
                and inbox_resp.status_code == 200
                and state_card.get("title") == "3 orders have no delivery state"
                and state_card.get("action_kind") == "fix_orders"
                and state_card.get("action_payload", {}).get("fix") == "buyer_state"
                and state_card.get("action_payload", {}).get("count") == 3
                and len(state_card.get("action_payload", {}).get("order_ids", [])) == 3
                and gstin_card.get("action_payload", {}).get("fix") == "buyer_gstin"
                and gstin_card.get("action_payload", {}).get("count") == 1
                and late_card.get("action_kind") == "confirm_late_credit"
                and len(late_card.get("action_payload", {}).get("choices", [])) == 2
                and late_card.get("title") == "Late Filer Pvt Ltd reported an old bill only now"
                and rate_card.get("title") == "1 Amazon invoice has an unclear GST rate"
                and rate_card.get("action_kind") == "open_setup"
                and buyer_card.get("title")
                == "2 Amazon invoices have a wrong customer GST number"
                and buyer_card.get("action_payload", {}).get("count") == 2
                and Decimal(inbox.get("snapshot", {}).get("money_at_risk_inr", "0.00"))
                == Decimal("150.00")
            )
            if not passed:
                alerts.append(
                    "Inbox cards mismatch: "
                    + json.dumps(
                        {
                            "ids": sorted(items),
                            "state": state_card.get("title"),
                            "gstin": gstin_card.get("title"),
                            "late": late_card.get("title"),
                            "rate": rate_card.get("title"),
                            "buyer": buyer_card.get("title"),
                            "risk": inbox.get("snapshot", {}).get("money_at_risk_inr"),
                            "g2b": g2b_resp.status_code,
                        }
                    )
                )
            metrics.update(
                {
                    "cards": len(items),
                    "state_count": state_card.get("action_payload", {}).get("count"),
                    "late_choices": len(
                        late_card.get("action_payload", {}).get("choices", [])
                    ),
                    "marketplace_cards": sum(
                        1 for item_id in items if item_id.startswith("marketplace-")
                    ),
                    "money_at_risk": inbox.get("snapshot", {}).get("money_at_risk_inr", ""),
                }
            )
            return ScenarioOutcome(
                feature_id="F06",
                scenario_id="FIX-TODO-CARDS",
                title="To-Do shows one fixable card per problem kind with single-count risk",
                passed=passed,
                safe_end_state=str(inbox.get("safe_end_state", "needs_review")),
                books_balanced=True,
                metrics=metrics,
                alerts=tuple(alerts),
                detail=(
                    "Grouped 3 missing-state orders and a wrong customer GST number into "
                    "fixable cards, showed the late bill confirm card and Amazon marketplace "
                    "cards, and counted Rs 150 risk once."
                    if passed
                    else f"To-Do card scenario failed: alerts={alerts}"
                ),
            )
        finally:
            set_workspace_store(None)


SCENARIOS = [("F06", scenario_todo_cards_one_per_kind)]
