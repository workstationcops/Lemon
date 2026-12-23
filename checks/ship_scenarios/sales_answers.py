"""Ship-readiness scenarios: refunds, products sold without GST and "GST is due" answers.

Seller in Maharashtra, buyer in Karnataka, so every amount of GST is IGST.
"""

from __future__ import annotations

import csv
import io
import tempfile
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore

_COLUMNS = [
    "Name", "Created at", "Financial Status", "Fulfillment Status", "Payment Method",
    "Shipping Province", "Shipping Country", "Subtotal", "Shipping", "Taxes", "Total",
    "Refunded Amount", "Lineitem quantity", "Lineitem name", "Lineitem price",
    "Lineitem sku", "Lineitem taxable", "Tax 1 Name", "Tax 1 Value", "Tax 2 Name",
    "Tax 2 Value",
]


def _row(name: str, product: str, price: str, sku: str, **cells: str) -> dict[str, str]:
    row = {
        "Name": name, "Lineitem quantity": "1", "Lineitem name": product,
        "Lineitem price": price, "Lineitem sku": sku, "Lineitem taxable": "true",
    }
    row.update({key.replace("_", " "): value for key, value in cells.items()})
    return row


def _order(total: str, subtotal: str, taxes: str, **cells: str) -> dict[str, str]:
    return {
        "Created at": "2026-12-03 10:00:00 +0530", "Financial_Status": "paid",
        "Fulfillment_Status": "fulfilled", "Payment_Method": "Razorpay",
        "Shipping_Province": "KA", "Shipping_Country": "IN", "Subtotal": subtotal,
        "Shipping": "0.00", "Taxes": taxes, "Total": total, **cells,
    }


def _csv(rows: list[dict[str, str]]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, fieldnames=_COLUMNS)
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()


class _Lemon:
    """The real app on an empty database, driven through its API."""

    def __init__(self) -> None:
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.headers = {"X-Lemon-CSRF": token}
        self.post(
            "/api/v1/workspace/profile",
            {
                "brand_name": "Sunbird Home Goods",
                "brand_gstin": "27AABCL1234C1Z4",
                "brand_state": "MH",
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
        )

    def post(self, path: str, body: dict[str, Any]) -> Any:
        return self.client.post(path, json=body, headers=self.headers)

    def upload(self, rows: list[dict[str, str]]) -> None:
        self.post(
            "/api/v1/workspace/sales/save",
            {
                "seller_state": "MH",
                "shopify_csv": _csv(rows),
                "recon_date": "2026-12-31",
                "return_period": "122026",
            },
        )

    def gstr3b(self) -> tuple[Decimal, Decimal, Decimal]:
        """(taxable value, IGST, value sold without GST) of the month's GSTR-3B."""
        response = self.post("/api/v1/filing/prepare/122026", {"as_of_date": "2027-01-05"})
        supplies = response.json()["gstr3b_payload"]["sup_details"]
        return (
            Decimal(str(supplies["osup_det"]["txval"])),
            Decimal(str(supplies["osup_det"]["iamt"])),
            Decimal(str(supplies.get("osup_nil_exmp", {}).get("txval", 0))),
        )


def _run(scenario_id: str, title: str, steps: Callable[[_Lemon], dict[str, bool]]) -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as folder:
        store = WorkspaceStore(Path(folder) / "answers.db")
        set_workspace_store(store)
        try:
            checks = steps(_Lemon())
            saved = store.get_latest_sales_summary(return_period="122026")
        finally:
            set_workspace_store(None)
    summary = saved[0] if saved else None
    balanced = summary is not None and sum(row.dr for row in summary.trial_balance) == sum(
        row.cr for row in summary.trial_balance
    )
    failed = [name for name, passed in checks.items() if not passed]
    return ScenarioOutcome(
        feature_id="F02",
        scenario_id=scenario_id,
        title=title,
        passed=balanced and not failed,
        safe_end_state=summary.safe_end_state.value if summary else "hard_integrity_block",
        books_balanced=balanced,
        metrics={"checks": len(checks), "failed": len(failed)},
        alerts=tuple(failed),
        detail="All figures match." if balanced and not failed else f"Failed: {failed}",
    )


def _refunds(lemon: _Lemon) -> dict[str, bool]:
    """Two orders of two tees (5%) with shipping (18%): one refunds the goods, one a tee and
    the shipping."""
    rows: list[dict[str, str]] = []
    for name, refunded in (("#1", "2100.00"), ("#2", "1168.00")):
        order = _order(
            "2218.00", "2100.00", "118.00", Shipping="118.00", Refunded_Amount=refunded,
            Financial_Status="partially_refunded", Tax_1_Name="IGST 5%", Tax_1_Value="100.00",
            Tax_2_Name="IGST 18%", Tax_2_Value="18.00",
        )
        rows.append(_row(name, "Cotton Tee", "1050.00", "TEE-1", **order))
        rows.append(_row(name, "Cotton Tee black", "1050.00", "TEE-2"))
    lemon.upload(rows)
    figures = lemon.gstr3b()
    # Sold 4,200.00 + 236.00. Taken back: 2,000.00 + 100.00 and 1,000.00 + 100.00 with 68.00.
    return {
        "return_is_1100_taxable_and_68_igst": figures[:2] == (Decimal("1100"), Decimal("68")),
    }


def _without_gst(lemon: _Lemon) -> dict[str, bool]:
    """A tee with a story book sold without GST, and a face serum sold without GST."""
    lemon.upload(
        [
            _row(
                "#1", "Cotton Tee", "1050.00", "TEE-1",
                **_order("1550.00", "1550.00", "50.00", Tax_1_Name="IGST 5%", Tax_1_Value="50.00"),
            ),
            _row("#1", "Story book", "500.00", "BOOK-1"),
            _row("#2", "Face serum", "1180.00", "SER-1", **_order("1180.00", "1180.00", "0.00")),
        ]
    )
    before = lemon.gstr3b()
    for sku, code in (("TEE-1", "61091000"), ("SER-1", "33049990")):
        lemon.post("/api/v1/hsn/overrides", {"sku": sku, "hsn_code": code})
    path = "/api/v1/workspace/sales/order-fixes"
    refused = lemon.post(path, {"fixes": [{"order_id": "#1", "gst_in_price": True}]})
    saved = lemon.post(
        path,
        {
            "fixes": [
                {"order_id": "#1", "zero_gst_confirmed": True},
                {"order_id": "#2", "gst_in_price": True},
            ]
        },
    )
    after = lemon.gstr3b()
    return {
        "taxed_tee_stays_in_the_return": before == (Decimal("1000"), Decimal("50"), Decimal("1680")),
        "unknown_rate_is_refused": refused.status_code == 422
        and "Story book" in refused.json().get("error", ""),
        "answers_saved": saved.status_code == 200,
        "serum_is_1000_plus_180_and_book_nil": after
        == (Decimal("2000"), Decimal("230"), Decimal("500")),
    }


def _too_much(lemon: _Lemon) -> dict[str, bool]:
    """A tee (5%) charged 18%: the founder confirms the tax code and pays what was charged."""
    lemon.post("/api/v1/hsn/overrides", {"sku": "TEE-1", "hsn_code": "61091000"})
    order = _order(
        "1180.00", "1180.00", "180.00", Tax_1_Name="IGST 18%", Tax_1_Value="180.00"
    )
    lemon.upload([_row("#1", "Cotton Tee", "1180.00", "TEE-1", **order)])

    def state() -> str:
        response = lemon.post("/api/v1/filing/prepare/122026", {"as_of_date": "2027-01-05"})
        return response.json()["safe_end_state"]

    before = state(), lemon.gstr3b()[:2]
    saved = lemon.post(
        "/api/v1/workspace/sales/order-fixes",
        {"fixes": [{"order_id": "#1", "charged_gst_confirmed": True}]},
    )
    figures = (Decimal("1000"), Decimal("180"))
    return {
        "too_much_gst_waits_for_an_answer": before == ("needs_review", figures),
        "answer_saved": saved.status_code == 200,
        "month_is_done_with_the_same_figures": (state(), lemon.gstr3b()[:2])
        == ("auto_verified", figures),
    }


def scenario_refunds_at_the_right_rate() -> ScenarioOutcome:
    return _run("ship_answers_refunds", "Refunds are taken back at the right rate", _refunds)


def scenario_products_sold_without_gst() -> ScenarioOutcome:
    return _run(
        "ship_answers_without_gst",
        "Products sold without GST can be finished inside Lemon",
        _without_gst,
    )


def scenario_charged_too_much() -> ScenarioOutcome:
    return _run(
        "ship_answers_charged_too_much",
        "An order charged too much GST can be confirmed",
        _too_much,
    )


SCENARIOS = [
    ("F02", scenario_refunds_at_the_right_rate),
    ("F02", scenario_products_sold_without_gst),
    ("F02", scenario_charged_too_much),
]
