"""Ship-readiness scenario: marketplace tax-report rows -> correct GST lines, months, merge & delete."""

from __future__ import annotations

import csv
import io
import tempfile
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore

BRAND_GSTIN = "27AABCL1234C1Z4"
AMAZON_HEADER = [
    "Seller Gstin",
    "Invoice Number",
    "Invoice Date",
    "Transaction Type",
    "Order Id",
    "Shipment Id",
    "Shipment Date",
    "Order Date",
    "Quantity",
    "Item Description",
    "Asin",
    "Hsn/sac",
    "Sku",
    "Ship From State",
    "Ship To State",
    "Ship To Country",
    "Invoice Amount",
    "Tax Exclusive Gross",
    "Total Tax Amount",
    "Cgst Rate",
    "Sgst Rate",
    "Igst Rate",
    "Cgst Tax",
    "Sgst Tax",
    "Igst Tax",
    "Principal Amount",
    "Principal Amount Basis",
    "Warehouse Id",
    "Fulfillment Channel",
    "Credit Note No",
    "Credit Note Date",
    "Customer Bill To Gstid",
]


def _csv(rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, AMAZON_HEADER, extrasaction="raise")
    writer.writeheader()
    for row in rows:
        writer.writerow({col: row.get(col, "") for col in AMAZON_HEADER})
    return buf.getvalue()


def _row(
    invoice: str,
    invoice_date: str,
    *,
    invoice_hsn: str = "61091000",
    taxable: str = "1000.00",
    cgst: str = "25.00",
    sgst: str = "25.00",
    igst: str = "0.00",
    ship_to: str = "MH",
    txn: str = "Shipment",
    credit_note_no: str = "",
    credit_note_date: str = "",
) -> dict[str, str]:
    total_tax = Decimal(cgst) + Decimal(sgst) + Decimal(igst)
    total = Decimal(taxable) + total_tax
    return {
        "Seller Gstin": BRAND_GSTIN,
        "Invoice Number": invoice,
        "Invoice Date": invoice_date,
        "Transaction Type": txn,
        "Order Id": f"ORD-{invoice}",
        "Shipment Id": f"SHP-{invoice}",
        "Shipment Date": invoice_date,
        "Order Date": invoice_date,
        "Quantity": "1",
        "Item Description": "Cotton Tee",
        "Asin": "B00SCN",
        "Hsn/sac": invoice_hsn,
        "Sku": "SKU-A",
        "Ship From State": "MH",
        "Ship To State": ship_to,
        "Ship To Country": "IN",
        "Invoice Amount": f"{total:.2f}",
        "Tax Exclusive Gross": taxable,
        "Total Tax Amount": f"{total_tax:.2f}",
        "Cgst Tax": cgst,
        "Sgst Tax": sgst,
        "Igst Tax": igst,
        "Principal Amount": taxable,
        "Principal Amount Basis": taxable,
        "Warehouse Id": "WH-1",
        "Fulfillment Channel": "FBA",
        "Credit Note No": credit_note_no,
        "Credit Note Date": credit_note_date,
        "Customer Bill To Gstid": "",
    }


def scenario_marketplace_gst_lines() -> ScenarioOutcome:
    """Verify multi-month GST lines, no-settlement behavior, merge/problem status & confirmed delete."""
    alerts: list[str] = []
    metrics: dict[str, object] = {}
    with tempfile.TemporaryDirectory() as tmp:
        store = WorkspaceStore(Path(tmp) / "mkt_sales_scenario.db")
        set_workspace_store(store)
        try:
            client = TestClient(app)
            token = client.get("/api/v1/security/csrf").json()["csrf_token"]
            headers = {"X-Lemon-CSRF": token}
            profile = client.post(
                "/api/v1/workspace/profile",
                json={
                    "brand_name": "Scenario Brand",
                    "brand_gstin": BRAND_GSTIN,
                    "brand_state": "MH",
                    "entity_type": "private_limited",
                    "prior_fy_turnover_inr": "80000000.00",
                },
                headers=headers,
            )
            rows = [
                _row("SC-MH-1", "05/12/2026", ship_to="MH"),
                _row(
                    "SC-KA-2",
                    "06/12/2026",
                    invoice_hsn="33049990",
                    taxable="2000.00",
                    cgst="0.00",
                    sgst="0.00",
                    igst="360.00",
                    ship_to="KA",
                ),
                _row(
                    "SC-DL-3",
                    "07/12/2026",
                    invoice_hsn="71171900",
                    taxable="1000.00",
                    cgst="0.00",
                    sgst="0.00",
                    igst="30.00",
                    ship_to="DL",
                ),
                _row(
                    "SC-CN-4",
                    "20/12/2026",
                    taxable="700.00",
                    cgst="0.00",
                    sgst="0.00",
                    igst="35.00",
                    ship_to="KL",
                    txn="Refund",
                    credit_note_no="SC-CN-4",
                    credit_note_date="20/12/2026",
                ),
                _row(
                    "SC-NOV-5",
                    "15/11/2026",
                    invoice_hsn="33049990",
                    taxable="5000.00",
                    cgst="0.00",
                    sgst="0.00",
                    igst="900.00",
                    ship_to="KA",
                ),
            ]
            first = client.post(
                "/api/v1/multichannel/import-csv",
                json={
                    "channel": "amazon_in",
                    "tax_report_csv": _csv(rows),
                    "brand_name": "Scenario Brand",
                    "recon_date": "2027-01-15",
                },
                headers=headers,
            )
            first_body = first.json()
            first_ok = (
                profile.status_code == 200
                and first.status_code == 200
                and first_body.get("safe_end_state") == "auto_verified"
                and set(first_body.get("affected_periods", [])) == {"122026", "112026"}
                and first_body.get("invoices_total") == 5
                and first_body.get("invoices_included") == 5
                and "Add the settlement file to check payouts and TCS."
                in first_body.get("payout_notes", [])
            )
            if not first_ok:
                alerts.append(f"First import mismatch: http={first.status_code} body={first_body}")
            dec_lines = store.get_period_marketplace_outward_lines("122026")
            nov_lines = store.get_period_marketplace_outward_lines("112026")
            metrics["dec_lines"] = len(dec_lines)
            metrics["nov_lines"] = len(nov_lines)
            if len(dec_lines) != 4 or len(nov_lines) != 1:
                alerts.append(f"Line counts wrong: dec={len(dec_lines)} nov={len(nov_lines)}")

            prep_nov = client.post(
                "/api/v1/filing/prepare/112026",
                json={"as_of_date": "2027-01-20"},
                headers=headers,
            )
            prep_nov_body = prep_nov.json()
            prep_dec = client.post(
                "/api/v1/filing/prepare/122026",
                json={"as_of_date": "2027-01-20"},
                headers=headers,
            )
            prep_dec_body = prep_dec.json()
            b2cs_dec = prep_dec_body.get("gstr1_payload", {}).get("b2cs", [])
            dec_map = {
                (row["pos"], Decimal(str(row["rt"]))): Decimal(str(row["txval"]))
                for row in b2cs_dec
            }
            hsn_codes = {
                row["hsn_sc"]
                for bucket in ("hsn_b2b", "hsn_b2c")
                for row in prep_dec_body.get("gstr1_payload", {})
                .get("hsn", {})
                .get(bucket, [])
            }
            prep_ok = (
                prep_nov.status_code == 200
                and prep_nov_body.get("gstr1_payload", {}).get("b2cs", [{}])[0].get("pos")
                == "29"
                and dec_map.get(("27", Decimal("5"))) == Decimal("1000.00")
                and dec_map.get(("29", Decimal("18"))) == Decimal("2000.00")
                and dec_map.get(("07", Decimal("3"))) == Decimal("1000.00")
                and dec_map.get(("32", Decimal("5"))) == Decimal("-700.00")
                and hsn_codes == {"61091000", "33049990", "71171900"}
            )
            if not prep_ok:
                alerts.append(
                    f"Prepare mismatch: nov={prep_nov.status_code} dec={prep_dec.status_code} "
                    f"b2cs={dec_map} hsn={sorted(hsn_codes)}"
                )

            bad_row = _row(
                "SC-BAD-RATE",
                "08/12/2026",
                taxable="1000.00",
                cgst="0.00",
                sgst="0.00",
                igst="115.00",
                ship_to="KA",
            )
            second = client.post(
                "/api/v1/multichannel/import-csv",
                json={
                    "channel": "amazon_in",
                    "tax_report_csv": _csv([bad_row]),
                    "brand_name": "Scenario Brand",
                    "recon_date": "2027-01-15",
                },
                headers=headers,
            )
            second_body = second.json().get("result", second.json())
            runs_after_second = len(store.list_marketplace_sales_runs(return_period="122026"))
            third = client.post(
                "/api/v1/multichannel/import-csv",
                json={
                    "channel": "amazon_in",
                    "tax_report_csv": _csv([bad_row]),
                    "brand_name": "Scenario Brand",
                    "recon_date": "2027-01-15",
                },
                headers=headers,
            )
            runs_after_third = len(store.list_marketplace_sales_runs(return_period="122026"))
            status_after = store.get_period_marketplace_status("122026")
            merge_ok = (
                second.status_code == 422
                and second_body.get("safe_end_state") == "needs_review"
                and any(
                    problem.get("code") == "MARKETPLACE_RATE_UNCLEAR"
                    for problem in second_body.get("gst_problems", [])
                )
                and third.status_code == 422
                and runs_after_second == runs_after_third
                and len(store.get_period_marketplace_outward_lines("122026")) == 4
                and status_after.get("invoices_total") == 5
                and status_after.get("invoices_included") == 4
                and len(status_after.get("problems", [])) == 1
            )
            if not merge_ok:
                alerts.append(
                    f"Merge/problem mismatch: second={second.status_code} "
                    f"runs={runs_after_second}/{runs_after_third} status={status_after}"
                )

            denied = client.request(
                "DELETE",
                "/api/v1/multichannel/runs/amazon_in/122026",
                json={"confirm": False},
                headers=headers,
            )
            deleted = client.request(
                "DELETE",
                "/api/v1/multichannel/runs/amazon_in/122026",
                json={"confirm": True},
                headers=headers,
            )
            delete_ok = (
                denied.status_code == 422
                and deleted.status_code == 200
                and store.get_period_marketplace_outward_lines("122026") == []
            )
            if not delete_ok:
                alerts.append(
                    f"Delete mismatch: denied={denied.status_code} deleted={deleted.status_code}"
                )
            passed = first_ok and prep_ok and merge_ok and delete_ok and not alerts
            metrics["problems_after_merge"] = len(status_after.get("problems", []))
            return ScenarioOutcome(
                feature_id="F12",
                scenario_id="MKT-GST-LINES-MONTHS-MERGE",
                title="Marketplace rows -> GST lines by month, real invoices, problems, merge & delete",
                passed=passed,
                safe_end_state="auto_verified" if passed else "needs_review",
                books_balanced=passed,
                metrics=metrics,
                alerts=tuple(alerts),
                detail=(
                    "Marketplace Amazon rows produced GST lines in Nov and Dec 2026 with real invoice numbers, "
                    "credit note, HSN Table 12, rate-problem reporting, idempotent merges, and confirmed month delete."
                    if passed
                    else "; ".join(alerts)
                ),
            )
        finally:
            set_workspace_store(None)
            store = None


SCENARIOS = [("F12", scenario_marketplace_gst_lines)]
