"""Ship-readiness scenarios for W2-Sales: month splitting, merges, per-rate GST, bank auto-opening & marketplace persistence."""

from __future__ import annotations

import csv
import io
import re
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.reconcile_sales import VALID_GST_RATE_SLABS, sanitize_gst_invoice_number
from src.export.gstn_gstr1 import (
    build_gstn_gstr1_payload,
    validate_gstn_gstr1_payload,
)
from src.schema import GSPOutwardSupplyLine

ROOT = Path(__file__).resolve().parents[2]
HDFC_SAMPLE = ROOT / "datasets" / "sample_banking" / "hdfc_dec_2026_statement.csv"
LEGAL_INVOICE_RE = re.compile(r"^[A-Za-z0-9/-]{1,16}$")

SHOPIFY_COLUMNS = [
    "Name",
    "Created at",
    "Financial Status",
    "Fulfillment Status",
    "Payment Method",
    "Shipping Province",
    "Shipping Country",
    "Buyer GSTIN",
    "Subtotal",
    "Shipping",
    "Discount Amount",
    "Taxes",
    "Total",
    "Refunded Amount",
    "Currency",
    "Lineitem quantity",
    "Lineitem name",
    "Lineitem price",
    "Lineitem sku",
    "Lineitem discount",
    "HSN",
]
SHIPROCKET_COLUMNS = [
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
RAZORPAY_COLUMNS = [
    "entity_id",
    "order_receipt",
    "type",
    "amount",
    "fee",
    "tax",
    "credit",
    "debit",
    "settlement_utr",
    "settled_at",
]

AMAZON_MTR_HEADER = [
    "Seller GSTIN",
    "Invoice Number",
    "Invoice Date",
    "Transaction Type",
    "Order ID",
    "Order Date",
    "Shipment ID",
    "SKU",
    "HSN/SAC",
    "Quantity",
    "Warehouse ID",
    "Ship From State",
    "Ship To State",
    "Customer Bill To GSTID",
    "Invoice Amount",
    "Tax Exclusive Gross",
    "Total Tax Amount",
    "CGST Tax",
    "SGST Tax",
    "UTGST Tax",
    "IGST Tax",
    "Compensatory Cess Tax",
    "Credit Note No",
    "TCS CGST Amount",
    "TCS SGST Amount",
    "TCS IGST Amount",
]

FLIPKART_SALES_HEADER = [
    "Seller GSTIN",
    "Order ID",
    "Order Item ID",
    "Buyer Invoice ID (Invoice Number)",
    "Buyer Invoice Date",
    "Order Date",
    "Event Type",
    "Event Sub Type",
    "SKU",
    "FSN",
    "HSN Code (HSN/SAC)",
    "Item Quantity",
    "Order Shipped From State",
    "Customer's Delivery State",
    "Customer's GSTIN",
    "Final Invoice Amount (Buyer Invoice Amount)",
    "Taxable Value (Final Invoice Amount -Taxes)",
    "IGST Amount (Rs.)",
    "CGST Amount (Rs.)",
    "SGST Amount (Rs.)",
    "Luxury Cess Amount (Rs.)",
    "TCS IGST Amount (Rs.)",
    "TCS CGST Amount (Rs.)",
    "TCS SGST Amount (Rs.)",
    "TDS 194O Amount (Rs.)",
    "Commission",
    "Fixed Fee",
    "Collection Fee",
    "Shipping Fee",
    "Reverse Shipping Fee",
    "Taxes on Marketplace Fee (GST)",
    "Bank Settlement Value (Settlement)",
]


def _csv(columns: list[str], rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, columns, extrasaction="raise")
    writer.writeheader()
    for row in rows:
        writer.writerow({col: row.get(col, "") for col in columns})
    return buf.getvalue()


def _order_rows(
    name: str,
    created: str,
    *,
    state: str = "MH",
    subtotal: str = "1000.00",
    taxes: str = "50.00",
    total: str = "1050.00",
    lines: list[dict[str, str]] | None = None,
) -> list[dict[str, str]]:
    specs = lines or [
        {"name": "Cotton Tee", "price": subtotal, "sku": "TEE-1", "qty": "1", "hsn": "610910"}
    ]
    rows: list[dict[str, str]] = []
    for idx, line in enumerate(specs):
        row: dict[str, str] = {
            "Name": name,
            "Created at": created,
            "Lineitem quantity": line.get("qty", "1"),
            "Lineitem name": line.get("name", "Cotton Tee"),
            "Lineitem price": line.get("price", subtotal),
            "Lineitem sku": line.get("sku", "TEE-1"),
            "Lineitem discount": "0.00",
            "HSN": line.get("hsn", "610910"),
        }
        if idx == 0:
            row.update(
                {
                    "Financial Status": "paid",
                    "Fulfillment Status": "fulfilled",
                    "Payment Method": "Razorpay",
                    "Shipping Province": state,
                    "Shipping Country": "IN",
                    "Buyer GSTIN": "",
                    "Subtotal": subtotal,
                    "Shipping": "0.00",
                    "Discount Amount": "0.00",
                    "Taxes": taxes,
                    "Total": total,
                    "Refunded Amount": "0.00",
                    "Currency": "INR",
                }
            )
        rows.append(row)
    return rows


def _sales_bundle(
    specs: list[dict[str, str]],
) -> tuple[str, str, str]:
    shopify_rows: list[dict[str, str]] = []
    ship_rows: list[dict[str, str]] = []
    rzp_rows: list[dict[str, str]] = []
    for spec in specs:
        name = spec["name"]
        created = spec["created"]
        total = spec.get("total", "1050.00")
        extra = {k: v for k, v in spec.items() if k not in {"name", "created"}}
        shopify_rows.extend(_order_rows(name, created, **extra))
        key = name.lstrip("#")
        base_day = date.fromisoformat(created[:10])
        ship_rows.append(
            {
                "Channel Order ID": name,
                "AWB Code": f"AWB{key}",
                "Courier Company": "Delhivery",
                "Status": "Delivered",
                "Payment Mode": "Prepaid",
                "Order Total": total,
                "COD Amount": "0.00",
                "Remitted Amount": "0.00",
                "Forward Freight": "0.00",
                "RTO Freight": "0.00",
                "Weight Discrepancy": "0.00",
                "Shipped Date": (base_day + timedelta(days=1)).isoformat(),
            }
        )
        rzp_rows.append(
            {
                "entity_id": f"pay_{key}",
                "order_receipt": name,
                "type": "payment",
                "amount": total,
                "fee": "0.00",
                "tax": "0.00",
                "credit": total,
                "debit": "0.00",
                "settlement_utr": f"UTR{key}",
                "settled_at": (base_day + timedelta(days=2)).isoformat(),
            }
        )
    return (
        _csv(SHOPIFY_COLUMNS, shopify_rows),
        _csv(SHIPROCKET_COLUMNS, ship_rows),
        _csv(RAZORPAY_COLUMNS, rzp_rows),
    )


def _amazon_clean_csvs() -> tuple[str, str]:
    mtr = _csv(
        AMAZON_MTR_HEADER,
        [
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Invoice Number": "INV-AMZ-1",
                "Invoice Date": "01/04/2026",
                "Transaction Type": "Shipment",
                "Order ID": "AMZ-1001",
                "Order Date": "31/03/2026",
                "Shipment ID": "SHP-AMZ-1",
                "SKU": "SKU-A",
                "HSN/SAC": "610910",
                "Quantity": "1",
                "Warehouse ID": "WH-MH",
                "Ship From State": "MH",
                "Ship To State": "KA",
                "Invoice Amount": "105000.00",
                "Tax Exclusive Gross": "100000.00",
                "Total Tax Amount": "5000.00",
                "IGST Tax": "5000.00",
                "TCS IGST Amount": "500.00",
            }
        ],
    )
    rows = [
        [
            "Settlement ID",
            "Settlement Start Date",
            "Settlement End Date",
            "Deposit Date",
            "Total Amount",
            "Currency",
            "Transaction Type",
            "Order ID",
            "SKU",
            "Posted Date",
            "Amount Type",
            "Amount Description",
            "Amount",
        ],
        [
            "SET-APR-1",
            "30.03.2026",
            "31.03.2026",
            "31.03.2026 19:30:00 UTC",
            "86700.00",
            "INR",
            "",
            "",
            "",
            "",
            "",
            "",
            "",
        ],
    ]
    for amount_type, description, amount in (
        ("ItemPrice", "Principal", "100000.00"),
        ("ItemPrice", "Tax", "5000.00"),
        ("ItemFees", "Commission", "-15000.00"),
        ("ItemFees", "GST on Commission", "-2700.00"),
        ("ItemWithheldTax", "TCS IGST", "-500.00"),
        ("ItemWithheldTax", "TDS Section 194-O", "-100.00"),
    ):
        rows.append(
            [
                "",
                "",
                "",
                "",
                "",
                "",
                "Order",
                "AMZ-1001",
                "SKU-A",
                "31.03.2026 19:30:00 UTC",
                amount_type,
                description,
                amount,
            ]
        )
    buf = io.StringIO()
    csv.writer(buf, delimiter="\t", lineterminator="\n").writerows(rows)
    return mtr, buf.getvalue()


def _flipkart_clean_csv() -> str:
    return _csv(
        FLIPKART_SALES_HEADER,
        [
            {
                "Seller GSTIN": "27AABCL1234C1Z4",
                "Order ID": "OD1001",
                "Order Item ID": "OD1001-1",
                "Buyer Invoice ID (Invoice Number)": "FLK-INV-1001",
                "Buyer Invoice Date": "2026-03-31T19:30:00Z",
                "Order Date": "31/03/2026",
                "Event Type": "Sale",
                "Event Sub Type": "Sale",
                "SKU": "SKU-A",
                "FSN": "FSN1",
                "HSN Code (HSN/SAC)": "610910",
                "Item Quantity": "1",
                "Order Shipped From State": "MAHARASHTRA",
                "Customer's Delivery State": "KARNATAKA",
                "Customer's GSTIN": "",
                "Final Invoice Amount (Buyer Invoice Amount)": "105000.00",
                "Taxable Value (Final Invoice Amount -Taxes)": "100000.00",
                "IGST Amount (Rs.)": "5000.00",
                "CGST Amount (Rs.)": "0",
                "SGST Amount (Rs.)": "0",
                "Luxury Cess Amount (Rs.)": "0",
                "TCS IGST Amount (Rs.)": "500.00",
                "TCS CGST Amount (Rs.)": "0",
                "TCS SGST Amount (Rs.)": "0",
                "TDS 194O Amount (Rs.)": "100.00",
                "Commission": "-10000.00",
                "Fixed Fee": "-500.00",
                "Collection Fee": "-200.00",
                "Shipping Fee": "-300.00",
                "Reverse Shipping Fee": "0",
                "Taxes on Marketplace Fee (GST)": "-1980.00",
                "Bank Settlement Value (Settlement)": "91420.00",
            }
        ],
    )


def scenario_w2_sales_months_merges_and_rates() -> ScenarioOutcome:
    """Multi-month split, same-month merge, mixed-rate lines, legal invoices & Table 13 range."""
    metrics: dict[str, object] = {}
    alerts: list[str] = []
    checks_ok = False
    state = "hard_integrity_block"
    balanced = False
    detail = "Sales month-splitting scenarios did not run."
    with tempfile.TemporaryDirectory() as tmp:
        store = WorkspaceStore(Path(tmp) / "w2_scenario_sales.db")
        set_workspace_store(store)
        try:
            client = TestClient(app)
            token = client.get("/api/v1/security/csrf").json()["csrf_token"]
            headers = {"X-Lemon-CSRF": token}
            first_specs = [
                {"name": "#1001", "created": "2026-11-15 10:00:00 +0530"},
                {"name": "#1002", "created": "2026-12-02 10:00:00 +0530"},
                {"name": "#1003", "created": "2027-01-05 10:00:00 +0530"},
            ]
            shop1, ship1, rzp1 = _sales_bundle(first_specs)
            r1 = client.post(
                "/api/v1/workspace/sales/save",
                json={
                    "seller_state": "MH",
                    "shopify_csv": shop1,
                    "shiprocket_csv": ship1,
                    "razorpay_csv": rzp1,
                },
                headers=headers,
            )
            b1 = r1.json()
            metrics["multi_month_http"] = r1.status_code
            metrics["affected_periods"] = b1.get("affected_periods")
            nov_after_1 = store.get_latest_sales_summary(return_period="112026")
            dec_after_1 = store.get_latest_sales_summary(return_period="122026")
            jan_after_1 = store.get_latest_sales_summary(return_period="012027")

            second_specs = [{"name": "#1004", "created": "2026-12-10 10:00:00 +0530"}]
            shop2, ship2, rzp2 = _sales_bundle(second_specs)
            r2 = client.post(
                "/api/v1/workspace/sales/save",
                json={
                    "seller_state": "MH",
                    "shopify_csv": shop2,
                    "shiprocket_csv": ship2,
                    "razorpay_csv": rzp2,
                },
                headers=headers,
            )
            b2 = r2.json()
            metrics["dec_merged_orders"] = b2.get("orders_merged_by_period", {}).get("122026")
            dec_after_2 = store.get_latest_sales_summary(return_period="122026")

            mixed_rows = _order_rows(
                "#2001",
                "2026-12-15 10:00:00 +0530",
                subtotal="2230.00",
                taxes="230.00",
                total="2230.00",
                lines=[
                    {
                        "name": "Cotton Tee",
                        "price": "1050.00",
                        "sku": "TEE-1",
                        "qty": "1",
                        "hsn": "610910",
                    },
                    {
                        "name": "Perfume",
                        "price": "1180.00",
                        "sku": "PRF-1",
                        "qty": "1",
                        "hsn": "330300",
                    },
                ],
            )
            mixed_shop = _csv(SHOPIFY_COLUMNS, mixed_rows)
            _, mixed_ship, mixed_rzp = _sales_bundle(
                [{"name": "#2001", "created": "2026-12-15 10:00:00 +0530", "total": "2230.00"}]
            )
            r3 = client.post(
                "/api/v1/workspace/sales/save",
                json={
                    "seller_state": "MH",
                    "shopify_csv": mixed_shop,
                    "shiprocket_csv": mixed_ship,
                    "razorpay_csv": mixed_rzp,
                },
                headers=headers,
            )
            b3 = r3.json()
            summary = b3.get("summary") or {}
            lines_raw = summary.get("outward_lines") or []
            rate_values = sorted({str(line.get("gst_rate_pct")) for line in lines_raw})
            metrics["dec_http"] = r3.status_code
            metrics["dec_rates"] = rate_values
            metrics["dec_outward_lines"] = len(lines_raw)

            legal_invoice_ok = bool(lines_raw) and all(
                LEGAL_INVOICE_RE.fullmatch(str(line.get("invoice_number") or line.get("doc_no") or ""))
                is not None
                for line in lines_raw
            )
            no_blended = all(
                Decimal(str(line.get("gst_rate_pct"))) in VALID_GST_RATE_SLABS
                for line in lines_raw
            )
            payload = build_gstn_gstr1_payload(
                gstin="27AABCL1234C1Z4",
                fp="122026",
                lines=[GSPOutwardSupplyLine.model_validate(line) for line in lines_raw],
            )
            gstr1_valid = validate_gstn_gstr1_payload(payload) == []
            doc_rows = [
                row
                for entry in payload["doc_issue"]["doc_det"]
                if entry["doc_num"] == 1
                for row in entry["docs"]
            ]
            metrics["doc_rows"] = len(doc_rows)
            month_split_ok = (
                r1.status_code == 200
                and b1.get("affected_periods") == ["112026", "122026", "012027"]
                and b1.get("orders_merged_by_period")
                == {"112026": 1, "122026": 1, "012027": 1}
                and b1.get("workspace", {}).get("active_return_period") == "012027"
                and nov_after_1 is not None
                and nov_after_1[0].total_orders == 1
                and dec_after_1 is not None
                and dec_after_1[0].total_orders == 1
                and jan_after_1 is not None
                and jan_after_1[0].total_orders == 1
            )
            merge_ok = (
                r2.status_code == 200
                and b2.get("orders_merged_by_period", {}).get("122026") == 2
                and dec_after_2 is not None
                and dec_after_2[0].total_orders == 2
                and r3.status_code == 200
                and len(lines_raw) == 4
            )
            checks_ok = (
                month_split_ok
                and merge_ok
                and legal_invoice_ok
                and no_blended
                and gstr1_valid
                and "5.00" in rate_values
                and "18.00" in rate_values
                and "11.50" not in rate_values
                and sanitize_gst_invoice_number("#1001") == "INV-1001"
            )
            state = str(b3.get("safe_end_state") or "hard_integrity_block")
            balanced = state == "auto_verified"
            detail = (
                "Split Nov/Dec/Jan uploads into separate months, merged Dec orders to 2, emitted 5% + 18% outward lines for mixed cart with legal invoice numbers and valid GSTR-1 Table 13 ranges."
                if checks_ok
                else f"Mismatch: r1={r1.status_code} b1={b1.get('affected_periods')} b2={b2.get('orders_merged_by_period')} lines={len(lines_raw)} rates={rate_values}"
            )
        finally:
            set_workspace_store(None)
    return ScenarioOutcome(
        feature_id="F02",
        scenario_id="W2-SALES-MONTHS-RATES",
        title="Shopify months split, merges by order number, per-rate GST lines & legal invoice numbers",
        passed=checks_ok,
        safe_end_state=state,
        books_balanced=balanced,
        metrics=metrics,
        alerts=tuple(alerts),
        detail=detail,
    )


def scenario_w2_bank_auto_opening_and_marketplace_runs() -> ScenarioOutcome:
    """Bank auto opening balance + persisted runs, and marketplace CSV persistence."""
    metrics: dict[str, object] = {}
    alerts: list[str] = []
    checks_ok = False
    state = "hard_integrity_block"
    balanced = False
    detail = "Bank/marketplace persistence scenario did not run."
    with tempfile.TemporaryDirectory() as tmp:
        store = WorkspaceStore(Path(tmp) / "w2_scenario_bank_market.db")
        set_workspace_store(store)
        try:
            client = TestClient(app)
            token = client.get("/api/v1/security/csrf").json()["csrf_token"]
            headers = {"X-Lemon-CSRF": token}
            hdfc_csv = HDFC_SAMPLE.read_text(encoding="utf-8")
            r_bank = client.post(
                "/api/v1/banking/upload-csv",
                files={"file": ("hdfc.csv", hdfc_csv.encode("utf-8-sig"), "text/csv")},
                data={"brand_name": "Scenario Brand", "bank_name": "HDFC Bank"},
                headers=headers,
            )
            bank_body = r_bank.json()
            bank_res = bank_body.get("result", bank_body)
            bank_codes = [e.get("code") for e in bank_res.get("exceptions", [])]
            r_runs = client.get("/api/v1/banking/runs", headers=headers)
            runs = r_runs.json().get("runs", [])
            bank_ok = (
                r_bank.status_code in (200, 422)
                and bank_res.get("safe_end_state") != "hard_integrity_block"
                and bank_res.get("computed_closing_balance") == "129021.41"
                and "BANK_RUNNING_BALANCE_MISMATCH" not in bank_codes
                and r_runs.status_code == 200
                and len(runs) >= 1
                and runs[0].get("opening_balance") == "250000.00"
            )
            r_garbage = client.post(
                "/api/v1/banking/upload-csv",
                files={"file": ("garbage.csv", b"a,b,c\n1,2,3\n", "text/csv")},
                data={"brand_name": "Scenario Brand"},
                headers=headers,
            )
            garbage_ok = r_garbage.status_code == 422

            mtr_csv, settlement_tsv = _amazon_clean_csvs()
            r_amz = client.post(
                "/api/v1/multichannel/import-csv",
                json={
                    "channel": "amazon_in",
                    "tax_report_csv": mtr_csv,
                    "settlement_csv": settlement_tsv,
                    "brand_name": "Scenario Brand",
                    "return_period": "042026",
                    "recon_date": "2026-04-30",
                    "aato_inr": "65000000.00",
                    "registered_state_gstins": {
                        "MH": "27AABCL1234C1Z4",
                        "KA": "29AABCL1234C1Z0",
                    },
                },
                headers=headers,
            )
            r_fk = client.post(
                "/api/v1/multichannel/import-csv",
                json={
                    "channel": "flipkart",
                    "tax_report_csv": _flipkart_clean_csv(),
                    "brand_name": "Scenario Brand",
                    "return_period": "042026",
                    "recon_date": "2026-04-30",
                    "aato_inr": "65000000.00",
                    "registered_state_gstins": {
                        "MH": "27AABCL1234C1Z4",
                        "KA": "29AABCL1234C1Z0",
                    },
                },
                headers=headers,
            )
            runs_resp = client.get(
                "/api/v1/multichannel/runs",
                params={"return_period": "042026"},
                headers=headers,
            )
            mkt_runs = runs_resp.json().get("runs", [])
            outward = store.get_period_marketplace_outward_lines("042026")
            outward_ok = bool(outward) and all(
                LEGAL_INVOICE_RE.fullmatch(line.doc_no) is not None
                and line.gst_rate_pct in VALID_GST_RATE_SLABS
                for line in outward
            )
            mkt_ok = (
                r_amz.status_code == 200
                and r_fk.status_code == 200
                and runs_resp.status_code == 200
                and len(mkt_runs) == 2
                and {run.get("channel") for run in mkt_runs} == {"amazon_in", "flipkart"}
                and outward_ok
            )
            metrics["bank_http"] = r_bank.status_code
            metrics["bank_runs"] = len(runs)
            metrics["bank_opening"] = runs[0].get("opening_balance") if runs else ""
            metrics["amazon_http"] = r_amz.status_code
            metrics["flipkart_http"] = r_fk.status_code
            metrics["marketplace_runs"] = len(mkt_runs)
            metrics["marketplace_outward_lines"] = len(outward)
            checks_ok = bank_ok and garbage_ok and mkt_ok
            state = "auto_verified" if checks_ok else "hard_integrity_block"
            balanced = checks_ok
            detail = (
                "HDFC CSV auto-inferred opening balance Rs 250000.00 with clean running balances and saved a bank run; garbage CSV refused 422; Amazon + Flipkart CSVs persisted runs and legal outward lines."
                if checks_ok
                else f"Mismatch: bank_ok={bank_ok} garbage_ok={garbage_ok} mkt_ok={mkt_ok} runs={len(runs)} mkt_runs={len(mkt_runs)} outward={len(outward)}"
            )
        finally:
            set_workspace_store(None)
    return ScenarioOutcome(
        feature_id="F12",
        scenario_id="W2-BANK-MARKETPLACE-PERSIST",
        title="Bank statement auto opening balance, saved runs & marketplace CSV persistence",
        passed=checks_ok,
        safe_end_state=state,
        books_balanced=balanced,
        metrics=metrics,
        alerts=tuple(alerts),
        detail=detail,
    )


SCENARIOS = [
    ("F02", scenario_w2_sales_months_merges_and_rates),
    ("F12", scenario_w2_bank_auto_opening_and_marketplace_runs),
]
