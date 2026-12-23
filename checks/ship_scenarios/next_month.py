"""Ship-readiness acceptance scenario: December's books still work on 17 January."""

from __future__ import annotations

import csv
import io
import json
import re
import tempfile
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from checks.fixed_day import today_is
from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from tests.ship_builders import shopify_csv, shopify_order

BRAND_GSTIN = "27AABCL1234C1Z4"


def _run(client: TestClient, metrics: dict[str, object]) -> bool:
    profile = client.post(
        "/api/v1/workspace/profile",
        json={
            "brand_name": "Kora Botanics Pvt Ltd",
            "brand_gstin": BRAND_GSTIN,
            "brand_state": "MH",
            "entity_type": "private_limited",
            "prior_fy_turnover_inr": "15000000.00",
        },
    )
    client.post(
        "/api/v1/workspace/sales/save",
        json={
            "seller_state": "MH",
            "shopify_csv": shopify_csv(shopify_order("#NM-1", "2026-12-05", "1050.00", "50.00")),
            "recon_date": "2026-12-15",
            "return_period": "122026",
        },
    )
    bill = client.post(
        "/api/v1/workspace/bills/save",
        json={
            "draft": {
                "bill_id": "NM-FOREIGN",
                "vendor_name": "Shopify Inc.",
                "invoice_no": "SHP-USD-122026",
                "invoice_date": "2026-12-10",
                "currency": "USD",
                "usd_amount": "39.00",
                "fx_rate": "85.00",
                "taxable_value": "3315.00",
                "total_amount": "3315.00",
                "confidence": "0.98",
                "founder_approved": True,
            }
        },
    )
    credit_file = client.post(
        "/api/v1/workspace/gstr2b/save",
        json={
            "gstr2b_json": json.dumps(
                {"data": {"rtnprd": "122026", "gstin": BRAND_GSTIN, "docdata": {"b2b": []}}}
            )
        },
    )
    answer = client.post(
        "/api/v1/founder/assist", json={"question": "How much GST do I owe this month?"}
    ).json()

    def export(export_format: str, period: str):
        return client.post(
            "/api/v1/export/ca-pack",
            json={
                "export_format": export_format,
                "use_workspace_books": True,
                "return_period": period,
            },
        )

    tally = export("tally_xml", "122026").json()
    zoho = export("zoho_csv", "122026").json()
    match = export("gstr2b_csv", "122026").json()
    november = {
        fmt: export(fmt, "112026") for fmt in ("tally_xml", "zoho_csv", "gstr2b_csv", "gstr3b_json")
    }
    xml = str(tally.get("content", ""))
    zoho_numbers = [
        row["Bill Number"] for row in csv.DictReader(io.StringIO(str(zoho.get("content", ""))))
    ]
    metrics.update(
        {
            "gst_first_line": str(answer.get("reply", "")).split("\n")[0],
            "gst_period": answer.get("card_data", {}).get("return_period"),
            "gst_to_pay": answer.get("card_data", {}).get("total_cash_payable"),
            "tally_vouchers": xml.count("<VOUCHER "),
            "tally_dates": sorted(set(re.findall(r"<DATE>(\d+)</DATE>", xml))),
            "zoho_numbers": zoho_numbers,
            "match_status": match.get("safe_end_state"),
            "match_rows": match.get("vouchers_exported"),
            "november": {
                fmt: [r.status_code, r.json().get("error")] for fmt, r in november.items()
            },
        }
    )
    no_bills = [422, "No bills are saved for November 2026."]
    no_file = [
        422,
        "Your GST credit file (GSTR-2B) for November 2026 is not uploaded yet. Upload it first.",
    ]
    return (
        profile.status_code == 200
        and bill.status_code == 200
        and credit_file.status_code == 200
        and metrics["gst_first_line"]
        == "No sales are saved for January 2027 yet. "
        "The GST you pay in January is for December 2026."
        and metrics["gst_period"] == "122026"
        # Rs 596.70 self-paid on the foreign bill; that credit then covers the sale's Rs 50.00.
        and metrics["gst_to_pay"] == "596.70"
        # December's sales on its last day, and the foreign bill with its self-paid GST.
        and metrics["tally_vouchers"] == 3
        and metrics["tally_dates"] == ["20261210", "20261231"]
        and zoho_numbers == ["SHP-USD-122026"]
        and metrics["match_status"] == "auto_verified"
        and metrics["match_rows"] == 1
        and metrics["november"]
        == {
            "tally_xml": no_bills,
            "zoho_csv": no_bills,
            "gstr2b_csv": no_file,
            "gstr3b_json": no_file,
        }
    )


@today_is(date(2027, 1, 17))
def _scenario_next_month() -> ScenarioOutcome:
    metrics: dict[str, object] = {}
    detail = ""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            set_workspace_store(WorkspaceStore(Path(tmp) / "next_month.db"))
            try:
                passed = _run(TestClient(app), metrics)
            finally:
                set_workspace_store(None)
    except Exception as exc:  # fail the scenario with the reason
        passed = False
        detail = f"{type(exc).__name__}: {exc}"
    return ScenarioOutcome(
        feature_id="F09",
        scenario_id="NEXT-MONTH",
        title="On 17 January December's GST, Tally, Zoho and GSTR-2B files are still right",
        passed=passed,
        safe_end_state="auto_verified" if passed else "hard_integrity_block",
        books_balanced=True,
        metrics=metrics,
        alerts=(),
        detail=detail
        or (
            "December is answered and exported; November is refused plainly."
            if passed
            else "A number or state differs; see the metrics."
        ),
    )


SCENARIOS = [("F09", _scenario_next_month)]
