"""Scenarios for the 12 founder features, from the audit of 24 December 2026.

Each one is a founder's normal day that gave a wrong answer or a dead end before the audit.
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from checks.scenario_types import ScenarioOutcome
from src.ai.shopify_graphql import ShopifyGraphQLClient
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore

PROFILE = {
    "brand_name": "Kaya Cotton Studio Pvt Ltd",
    "brand_gstin": "27AABCL1234C1Z4",
    "brand_state": "MH",
    "entity_type": "private_limited",
    "prior_fy_turnover_inr": "25000000.00",
}
ORDERS = (
    "Name,Created at,Financial Status,Fulfillment Status,Payment Method,Shipping Name,"
    "Shipping Province,Subtotal,Shipping,Discount Amount,Taxes,Total,Currency,"
    "Lineitem quantity,Lineitem name,Lineitem price,Lineitem sku,Notes\n"
    "K-1,2026-12-05 10:00:00 +0530,pending,fulfilled,Cash on Delivery (COD),Diya,Maharashtra,"
    "1000.00,0.00,0.00,50.00,1050.00,INR,1,Cotton Tee,1050.00,TEE-1,"
)
COURIER = (
    "Channel Order ID,AWB Code,Courier Company,Status,Payment Mode,Order Total,COD Amount,"
    "Remitted Amount,Remittance UTR,Remittance Date,Forward Freight,RTO Freight,"
    "Weight Discrepancy,Shipped Date,RTO Delivered Date\n"
    "K-1,AWB1,Delhivery,Delivered,COD,1050.00,1050.00,1050.00,UTR9,2026-12-15,60.00,0.00,0.00,2026-12-06,"
)
OLD_NAME_BANK = (
    "Date\tNarration\tChq/Ref No\tValue Date\tWithdrawal Amt\tDeposit Amt\tClosing Balance\n"
    "01/12/26\tUPI SALARY RAVI\tSAL1\t01/12/26\t5000.00\t\t95000.00\n"
    "15/12/26\tNEFT SHIPROCKET UTR9\tUTR9\t15/12/26\t\t1050.00\t96050.00\n"
)


@contextmanager
def _new_brand() -> Iterator[TestClient]:
    with tempfile.TemporaryDirectory() as tmp, today_is(date(2027, 1, 12)):
        set_workspace_store(WorkspaceStore(Path(tmp) / "twelve.db"))
        try:
            client = TestClient(app)
            client.post("/api/v1/workspace/profile", json=PROFILE).raise_for_status()
            yield client
        finally:
            set_workspace_store(None)


def _outcome(
    feature_id: str, scenario_id: str, title: str, facts: dict[str, tuple[object, object]], good: str
) -> ScenarioOutcome:
    """Compare what the founder got with what is right, and name every difference."""
    wrong = {name: pair for name, pair in facts.items() if pair[0] != pair[1]}
    return ScenarioOutcome(
        feature_id=feature_id,
        scenario_id=scenario_id,
        title=title,
        passed=not wrong,
        safe_end_state="auto_verified" if not wrong else "hard_integrity_block",
        books_balanced=not wrong,
        metrics={name: str(pair[0]) for name, pair in facts.items()},
        alerts=(),
        detail=good if not wrong else f"Got, expected: {wrong}",
    )


def _files_arrive_one_by_one() -> ScenarioOutcome:
    with _new_brand() as client:
        first = client.post(
            "/api/v1/workspace/sales/save",
            json={"seller_state": "MH", "shopify_csv": ORDERS, "shiprocket_csv": "", "razorpay_csv": ""},
        ).json()
        later = client.post(
            "/api/v1/workspace/sales/save",
            json={"seller_state": "MH", "shopify_csv": "", "shiprocket_csv": COURIER, "razorpay_csv": ""},
        ).json()
        bank = client.post(
            "/api/v1/banking/upload-csv",
            files={"file": ("statement.xls", OLD_NAME_BANK.encode(), "application/vnd.ms-excel")},
        ).json()
        bank = bank.get("result") or bank
    return _outcome(
        "F02",
        "TWELVE-FILES-ONE-BY-ONE",
        "A courier file added days after the orders, and a bank .xls that is really text",
        {
            "cod_pending_before": (first["summary"]["cod_pending_total"], "1050.00"),
            "cod_paid_after": (later["summary"]["cod_remitted_total"], "1050.00"),
            "orders_not_doubled": (later["summary"]["total_orders"], 1),
            "bank_rows_read": (bank["rows_processed"], 2),
        },
        "The courier file found its order, COD moved to paid, and both bank lines were read.",
    )


def _landlord_without_gst() -> ScenarioOutcome:
    with _new_brand() as client:
        client.post(
            "/api/v1/workspace/bills/save",
            json={"draft": {
                "bill_id": "RENT", "source": "pdf_digital", "vendor_name": "Sharma Properties",
                "invoice_no": "R-12", "invoice_date": "2026-12-24", "description": "Office rent",
                "taxable_value": "60000.00", "total_amount": "60000.00", "confidence": "1.00",
                "founder_approved": True,
            }},
        )
        check = client.post(
            "/api/v1/tds/pre-pay-check",
            json={"section": "194I_LAND", "vendor_name": "Sharma Properties", "invoice_no": "R-12",
                  "vendor_pan_available": False, "invoice_date": "2026-12-24",
                  "invoice_taxable_inr": "60000.00"},
        ).json()
    return _outcome(
        "F03",
        "TWELVE-PAY-THE-LANDLORD",
        "Rent of Rs 60,000 to a landlord without a GST number or PAN",
        {
            "warning": (check["warning_level"], "crossed"),
            "tds": (check["calculation"]["total_tds_payable"], "12000.00"),
            "pay_landlord": (check["calculation"]["net_payable_to_vendor"], "48000.00"),
        },
        "Lemon says to keep Rs 12,000 TDS and pay Rs 48,000, without GST the landlord never charged.",
    )


def _shopify_month_out_of_reach() -> ScenarioOutcome:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        asked.append("scopes" if "accessScopes" in query else "orders")
        found = {"accessScopes": [{"handle": "read_orders"}]}
        return httpx.Response(200, json={"data": {"currentAppInstallation": found}})

    with today_is(date(2027, 1, 12)):
        orders, problem = ShopifyGraphQLClient(
            access_token="test-token",  # noqa: S106  # made up, never leaves this process
            offline_mode=False,
            transport=httpx.MockTransport(answer),
        ).fetch_orders(
            shop_domain="kaya.myshopify.com", start_date=date(2026, 10, 1), end_date=date(2026, 10, 31)
        )
    return _outcome(
        "F08",
        "TWELVE-SHOPIFY-60-DAYS",
        "Syncing October in January, when Shopify only shares the last 60 days",
        {
            "orders_saved": (len(orders), 0),
            "founder_is_told": ("would be incomplete" in problem, True),
            "asked": (asked, ["scopes"]),
        },
        "Lemon refused the half month and asked for the Shopify CSV instead of saving wrong sales.",
    )


SCENARIOS: list[tuple[str, Callable[[], ScenarioOutcome]]] = [
    ("F02", _files_arrive_one_by_one),
    ("F03", _landlord_without_gst),
    ("F08", _shopify_month_out_of_reach),
]
