"""Ship-readiness acceptance scenario: the CA's books show the GST of the return."""

from __future__ import annotations

import base64
import csv
import io
import json
import tempfile
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

from defusedxml import ElementTree as ET
from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from tests.ship_builders import shipment, shiprocket_csv, shopify_csv, shopify_order
from tests.test_ship_marketplace_sales import _amazon_csv, _amazon_row

BRAND_GSTIN = "27AABCL1234C1Z4"
ACCOUNTS = {"iamt": "Output_IGST", "camt": "Output_CGST", "samt": "Output_SGST"}
# October: Rs 360 IGST and 25 + 25. That Rs 360 order comes back on 10 December.
# December: 125 + 125 from the website and Rs 100 IGST from Amazon.
EXPECTED = {
    "102026": ["360.00", "25.00", "25.00"],
    "122026": ["-260.00", "125.00", "125.00"],
}
# Money & Tax: October 2,360 + 1,050; December 5,250 less the 2,360 that came back then.
EXPECTED_SALES = {"102026": "3410.00", "122026": "2890.00"}


def _save(client: TestClient) -> None:
    client.post(
        "/api/v1/workspace/profile",
        json={
            "brand_name": "Kora Botanics Pvt Ltd",
            "brand_gstin": BRAND_GSTIN,
            "brand_state": "MH",
            "entity_type": "private_limited",
            "prior_fy_turnover_inr": "15000000.00",
        },
    )
    back = shipment(
        "#CB-1",
        "2360.00",
        status="RTO Delivered",
        shipped="2026-10-06",
        RTO_Delivered_Date="2026-12-10",
    )
    months = {
        "102026": (
            shopify_order("#CB-1", "2026-10-05", "2360.00", "360.00", state="KA")
            + shopify_order("#CB-2", "2026-10-06", "1050.00", "50.00"),
            [back, shipment("#CB-2", "1050.00", shipped="2026-10-07")],
        ),
        "122026": (
            shopify_order("#CB-3", "2026-12-05", "5250.00", "250.00"),
            [shipment("#CB-3", "5250.00")],
        ),
    }
    for period, (rows, ships) in months.items():
        client.post(
            "/api/v1/workspace/sales/save",
            json={
                "seller_state": "MH",
                "shopify_csv": shopify_csv(rows),
                "shiprocket_csv": shiprocket_csv(ships),
                "return_period": period,
            },
        )
    amazon = _amazon_row(
        invoice="CB-AZ-1",
        invoice_date="06/12/2026",
        taxable="2000.00",
        cgst="0.00",
        sgst="0.00",
        igst="100.00",
        ship_to="DL",
    )
    client.post(
        "/api/v1/multichannel/import-csv",
        json={
            "channel": "amazon_in",
            "tax_report_csv": _amazon_csv([amazon]),
            "brand_name": "Kora Botanics Pvt Ltd",
        },
    )


def _gst_of_month(client: TestClient, period: str) -> dict[str, list[str]]:
    """GST on sales in the return, in the trial balance and in the Tally file."""
    answer = client.get(f"/api/v1/export/ca-audit-pack/{period}", params={"format": "json"})
    with zipfile.ZipFile(io.BytesIO(base64.b64decode(answer.json()["zip_base64"]))) as pack:
        filed = json.loads(pack.read(f"01_gst_filing/gstr3b_offline_{period}.json"), parse_float=Decimal)
        books = pack.read(f"03_books_and_tally/trial_balance_{period}.csv").decode("utf-8")
        tally = pack.read(f"03_books_and_tally/tally_prime_vouchers_{period}.xml").decode("utf-8")
    trial: dict[str, Decimal] = {}
    for row in csv.DictReader(io.StringIO(books)):
        trial[row["account"]] = Decimal(row["credit_inr"]) - Decimal(row["debit_inr"])
    entries: dict[str, Decimal] = {}
    for line in ET.fromstring(tally).findall(".//ALLLEDGERENTRIES.LIST"):
        name = line.findtext("LEDGERNAME") or ""
        entries[name] = entries.get(name, Decimal("0.00")) + Decimal(line.findtext("AMOUNT"))
    table = filed["sup_details"]["osup_det"]
    return {
        "return": [str(Decimal(table[head])) for head in ACCOUNTS],
        "trial_balance": [str(trial.get(account)) for account in ACCOUNTS.values()],
        "tally": [str(entries.get(account)) for account in ACCOUNTS.values()],
    }


def _sales_after_returns(client: TestClient, period: str) -> str:
    state = client.get("/api/v1/workspace/state", params={"return_period": period}).json()
    return str(state["latest_sales_recon"]["sales_after_returns_total"])


@today_is(date(2027, 1, 17))
def _scenario_ca_books() -> ScenarioOutcome:
    metrics: dict[str, object] = {}
    detail = ""
    passed = False
    try:
        with tempfile.TemporaryDirectory() as tmp:
            set_workspace_store(WorkspaceStore(Path(tmp) / "ca_books.db"))
            try:
                client = TestClient(app)
                _save(client)
                metrics.update({period: _gst_of_month(client, period) for period in EXPECTED})
                sales = {period: _sales_after_returns(client, period) for period in EXPECTED}
            finally:
                set_workspace_store(None)
        passed = sales == EXPECTED_SALES and all(
            value == EXPECTED[period]
            for period in EXPECTED
            for value in metrics[period].values()  # type: ignore[attr-defined]
        )
        metrics["sales_after_returns"] = sales
    except Exception as exc:  # fail the scenario with the reason
        detail = f"{type(exc).__name__}: {exc}"
    return ScenarioOutcome(
        feature_id="F09",
        scenario_id="CA-BOOKS",
        title="Return, trial balance and Tally show the same GST, with Amazon and a late return",
        passed=passed,
        safe_end_state="auto_verified" if passed else "hard_integrity_block",
        books_balanced=True,
        metrics=metrics,
        alerts=(),
        detail=detail
        or (
            "October and December show the same GST in all three files, and a return counts in the "
            "month it came back."
            if passed
            else "A number differs; see the metrics."
        ),
    )


SCENARIOS = [("F09", _scenario_ca_books)]
