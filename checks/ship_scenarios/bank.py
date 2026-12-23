"""Ship-readiness scenarios: an uploaded bank statement finds saved payouts and bills."""

from __future__ import annotations

import csv
import io
import tempfile
from collections.abc import Callable
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from checks.ship_scenarios import mkt_sales
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore

SAMPLE_STATEMENT = (
    Path(__file__).resolve().parents[2]
    / "datasets"
    / "sample_banking"
    / "hdfc_dec_2026_statement.csv"
)
STATEMENT_HEADER = [
    "Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.", "Deposit Amt.",
    "Closing Balance",
]
RAZORPAY_HEADER = [
    "entity_id", "type", "debit", "credit", "amount", "currency", "fee", "tax", "settled",
    "settled_at", "settlement_utr", "order_receipt", "method",
]
SHIPROCKET_HEADER = [
    "Channel Order ID", "AWB Code", "Courier Company", "Status", "Payment Mode", "Order Total",
    "COD Amount", "Remitted Amount", "Remittance UTR", "Remittance Date", "Forward Freight",
    "RTO Freight", "Weight Discrepancy", "Shipped Date",
]
SHOPIFY_HEADER = [
    "Name", "Email", "Financial Status", "Created at", "Currency", "Subtotal", "Shipping",
    "Taxes", "Total", "Shipping Province", "Shipping Country", "Payment Method", "HSN",
    "Lineitem quantity", "Lineitem name", "Lineitem price",
]
SETTLEMENT_HEADER = [
    "Settlement ID", "Deposit Date", "Total Amount", "Currency", "Transaction Type",
    "Order ID", "SKU", "Posted Date", "Amount Type", "Amount Description", "Amount",
]
FLIPKART_HEADER = [
    "Seller GSTIN", "Order ID", "Order Item ID", "Buyer Invoice ID (Invoice Number)",
    "Buyer Invoice Date", "Order Date", "Event Type", "Event Sub Type", "SKU",
    "HSN Code (HSN/SAC)", "Item Quantity", "Order Shipped From State",
    "Customer's Delivery State", "Final Invoice Amount (Buyer Invoice Amount)",
    "Taxable Value (Final Invoice Amount -Taxes)", "IGST Amount (Rs.)", "CGST Amount (Rs.)",
    "SGST Amount (Rs.)",
]


def _csv(header: list[str], rows: list[dict[str, str]], delimiter: str = ",") -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, header, delimiter=delimiter, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def _statement(lines: list[tuple[str, str, str, str]], opening: str = "50000.00") -> str:
    """lines: (DD/MM/YY, narration, money out, money in)."""
    balance = Decimal(opening)
    rows = []
    for number, (day, narration, out, into) in enumerate(lines, start=1):
        balance += Decimal(into or "0") - Decimal(out or "0")
        rows.append(
            dict(
                zip(
                    STATEMENT_HEADER,
                    [day, narration, f"REF{number}", day, out, into, f"{balance:.2f}"],
                    strict=True,
                )
            )
        )
    return _csv(STATEMENT_HEADER, rows)


class _App:
    """The real API over a temporary database."""

    def __init__(self, folder: str, name: str) -> None:
        self.store = WorkspaceStore(Path(folder) / f"{name}.db")
        set_workspace_store(self.store)
        self.client = TestClient(app)
        token = self.client.get("/api/v1/security/csrf").json()["csrf_token"]
        self.headers = {"X-Lemon-CSRF": token}

    def post(self, path: str, **kwargs: object) -> dict:
        response = self.client.post(path, headers=self.headers, **kwargs)  # type: ignore[arg-type]
        if response.status_code not in (200, 201, 422):
            raise RuntimeError(f"{path} answered {response.status_code}: {response.text[:200]}")
        return response.json()

    def profile(self) -> None:
        self.post(
            "/api/v1/workspace/profile",
            json={
                "brand_name": "Bank Scenario Brand",
                "brand_gstin": mkt_sales.BRAND_GSTIN,
                "brand_state": "MH",
                "entity_type": "private_limited",
                "prior_fy_turnover_inr": "15000000.00",
            },
        )

    def upload(self, statement: str, **data: str) -> dict:
        body = self.post(
            "/api/v1/banking/upload-csv",
            files={"file": ("statement.csv", statement.encode(), "text/csv")},
            data=data,
        )
        return body.get("result", body)


def _outcome(
    scenario_id: str,
    title: str,
    result: dict,
    checks: dict[str, tuple[object, object]],
    good: str,
) -> ScenarioOutcome:
    alerts = tuple(
        f"{name}: got {got!r}, wanted {wanted!r}"
        for name, (got, wanted) in checks.items()
        if got != wanted
    )
    return ScenarioOutcome(
        feature_id="F11",
        scenario_id=scenario_id,
        title=title,
        passed=not alerts,
        safe_end_state=str(result.get("safe_end_state", "needs_review")),
        books_balanced=bool(result.get("books_balanced", False)),
        metrics={name: str(got)[:200] for name, (got, _) in checks.items()},
        alerts=alerts,
        detail=good if not alerts else f"{title} failed: {'; '.join(alerts)}"[:600],
    )


def _run(name: str, body: Callable[[_App], ScenarioOutcome]) -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as folder:
        try:
            return body(_App(folder, name))
        finally:
            set_workspace_store(None)


def scenario_sample_brand_statement() -> ScenarioOutcome:
    """Sample brand + sample HDFC statement: 7 of 9 lines, the other two stay open."""

    def body(lemon: _App) -> ScenarioOutcome:
        lemon.post("/api/v1/workspace/seed-sample", json={})
        result = lemon.upload(
            SAMPLE_STATEMENT.read_text(encoding="utf-8"), opening_balance="250000.00"
        )
        statuses = [line["status"] for line in result["lines"]]
        return _outcome(
            "FIX-BANK-SAMPLE",
            "Sample bank statement finds the sample payouts and bills",
            result,
            {
                "matched": (result["matched_count"], 7),
                "rows": (result["rows_processed"], 9),
                "razorpay": (statuses.count("matched_razorpay_payout"), 2),
                "courier_cod": (statuses.count("matched_cod_remittance"), 1),
                "bills": (statuses.count("matched_vendor_bill"), 3),
                "open_lines": (
                    [
                        line["debit"]
                        for line in result["lines"]
                        if line["status"] == "unmatched_suspense"
                    ],
                    ["7070.00", "4500.00"],
                ),
                "open_amount": (result["unmatched_suspense_inr"], "11570.00"),
                "closing": (result["computed_closing_balance"], "129021.41"),
            },
            "7 of 9 sample lines were matched; the GST challan and the personal UPI stay open.",
        )

    return _run("bank_sample", body)


def scenario_grouped_payouts_and_missing_one() -> ScenarioOutcome:
    """Payments and a refund of one transfer are one bank line; an absent payout is named."""

    def body(lemon: _App) -> ScenarioOutcome:
        lemon.profile()
        order = {
            "Name": "#701", "Email": "buyer@example.com", "Financial Status": "paid",
            "Created at": "2026-12-05 10:00:00 +0530", "Currency": "INR", "Subtotal": "1050.00",
            "Shipping": "0.00", "Taxes": "50.00", "Total": "1050.00", "Shipping Province": "MH",
            "Shipping Country": "IN", "Payment Method": "Razorpay", "HSN": "61091000",
            "Lineitem quantity": "1", "Lineitem name": "Tee", "Lineitem price": "1050.00",
        }
        payments = [
            dict(
                zip(
                    RAZORPAY_HEADER,
                    [entity, kind, debit, credit, debit if kind == "refund" else credit, "INR",
                     "0.00", "0.00", "1", day, utr, "#701", "upi"],
                    strict=True,
                )
            )
            for entity, kind, debit, credit, day, utr in (
                ("pay_1", "payment", "0.00", "1050.00", "2026-12-08", "HDFCR52026120801"),
                ("pay_2", "payment", "0.00", "1050.00", "2026-12-08", "HDFCR52026120801"),
                ("rfnd_1", "refund", "300.00", "0.00", "2026-12-08", "HDFCR52026120801"),
                ("pay_3", "payment", "0.00", "640.00", "2026-12-09", "HDFCR52026120999"),
            )
        ]
        parcels = [
            dict(
                zip(
                    SHIPROCKET_HEADER,
                    [order_no, f"AWB{order_no[1:]}", "Delhivery", "Delivered", "COD", cod, cod,
                     cod, "SRUTR0000001", "2026-12-09", "0.00", "0.00", "0.00", "2026-12-05"],
                    strict=True,
                )
            )
            for order_no, cod in (("#801", "1499.00"), ("#802", "501.00"))
        ]
        lemon.post(
            "/api/v1/workspace/sales/save",
            json={
                "seller_state": "MH",
                "shopify_csv": _csv(SHOPIFY_HEADER, [order]),
                "razorpay_csv": _csv(RAZORPAY_HEADER, payments),
                "shiprocket_csv": _csv(SHIPROCKET_HEADER, parcels),
                "recon_date": "2026-12-31",
            },
        )
        result = lemon.upload(
            _statement(
                [
                    ("08/12/26", "NEFT CR-RAZORPAY SOFTWARE", "", "1800.00"),
                    ("10/12/26", "NEFT CR-BIGFOOT RETAIL SOLUTIONS", "", "2000.00"),
                    ("20/12/26", "UPI DR-SWEET SHOP", "500.00", ""),
                ]
            )
        )
        missing = [
            item["narration"]
            for item in result["exceptions"]
            if item["code"] == "EXPECTED_PAYOUT_NOT_IN_BANK"
        ]
        return _outcome(
            "FIX-BANK-PAYOUTS",
            "Grouped Razorpay and COD payouts are found and an absent payout is named",
            result,
            {
                "statuses": (
                    [line["status"] for line in result["lines"]],
                    ["matched_razorpay_payout", "matched_cod_remittance", "unmatched_suspense"],
                ),
                "missing": (
                    missing,
                    [
                        "The Razorpay payout of ₹640.00 (9 Dec 2026) is not in this statement. "
                        "If it went to another account, ignore this."
                    ],
                ),
                "summary": (
                    result["plain_english_summary"],
                    "2 of 3 lines match your payouts and bills. 1 line needs a look (₹500.00). "
                    "Closing balance ₹53,300.00. 1 payout is not in this statement (₹640.00).",
                ),
            },
            "Net-of-refund Razorpay and two-parcel COD transfers matched; the 640 payout is named.",
        )

    return _run("bank_payouts", body)


def scenario_marketplace_payouts() -> ScenarioOutcome:
    """Payout files of Amazon and Flipkart are kept and found in a later bank statement."""

    def body(lemon: _App) -> ScenarioOutcome:
        lemon.profile()
        amazon_payout = _csv(
            SETTLEMENT_HEADER,
            [
                {
                    "Settlement ID": "11500000001", "Deposit Date": "09.12.2026 10:00:00 UTC",
                    "Total Amount": "1045.00", "Currency": "INR",
                },
                {
                    "Transaction Type": "Order", "Order ID": "ORD-1", "SKU": "SKU-A",
                    "Posted Date": "08.12.2026 10:00:00 UTC", "Amount Type": "ItemPrice",
                    "Amount Description": "Principal", "Amount": "1045.00",
                },
            ],
            delimiter="\t",
        )
        flipkart_header = [
            "NEFT ID", "Payment Date", "Order ID", "Order Item ID", "Order Item Value",
            "Marketplace Fee", "Taxes", "TCS", "TDS", "Bank Settlement Value",
        ]
        flipkart_payout = _csv(
            flipkart_header,
            [
                dict(
                    zip(
                        flipkart_header,
                        ["AXISCN0012345678", paid, order, f"{order}-1", "1050.00", "0", "0",
                         "0", "0", value],
                        strict=True,
                    )
                )
                for paid, order, value in (
                    ("08/12/2026", "OD1", "900.00"),
                    ("09/12/2026", "OD2", "-100.00"),
                )
            ],
        )
        flipkart_sale = dict(
            zip(
                FLIPKART_HEADER,
                [mkt_sales.BRAND_GSTIN, "OD1", "OD1-1", "FK-1", "08/12/2026", "08/12/2026",
                 "Sale", "Sale", "SKU-A", "61091000", "1", "MH", "MH", "1050.00", "1000.00",
                 "0.00", "25.00", "25.00"],
                strict=True,
            )
        )
        for channel, report, payout in (
            ("amazon_in", mkt_sales._csv([mkt_sales._row("AM-1", "08/12/2026")]), amazon_payout),
            ("flipkart", _csv(FLIPKART_HEADER, [flipkart_sale]), flipkart_payout),
        ):
            lemon.post(
                "/api/v1/multichannel/import-csv",
                json={
                    "channel": channel,
                    "tax_report_csv": report,
                    "settlement_csv": payout,
                    "recon_date": "2027-01-15",
                },
            )
        result = lemon.upload(
            _statement(
                [
                    ("10/12/26", "NEFT CR-AMAZON SELLER SERVICES", "", "1045.00"),
                    ("10/12/26", "NEFT CR-AXISCN0012345678-FKRT", "", "800.00"),
                ]
            )
        )
        return _outcome(
            "FIX-BANK-MARKETPLACE",
            "Amazon and Flipkart payouts are found in the bank statement",
            result,
            {
                "statuses": (
                    [line["status"] for line in result["lines"]],
                    ["matched_marketplace_payout", "matched_marketplace_payout"],
                ),
                "state": (result["safe_end_state"], "auto_verified"),
                "summary": (
                    result["plain_english_summary"],
                    "All 2 lines match your payouts and bills. Closing balance ₹51,845.00.",
                ),
            },
            "Saved Amazon and Flipkart transfers (900 less 100) were both found in the bank.",
        )

    return _run("bank_marketplace", body)


SCENARIOS = [
    ("F11", scenario_sample_brand_statement),
    ("F11", scenario_grouped_payouts_and_missing_one),
    ("F11", scenario_marketplace_payouts),
]
