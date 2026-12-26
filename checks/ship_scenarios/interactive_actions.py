"""Ship-readiness acceptance scenarios for the More Interactive (Track B) pack."""

from __future__ import annotations

import json
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.schemas import GSTR2BNearMatchSuggestion

BRAND_GSTIN = "27AABCL1234C1Z4"
VENDOR_GSTIN = "27AABCP3322K1ZI"
PROFILE = {
    "brand_name": "Ship Interactive Brands Pvt Ltd",
    "brand_gstin": BRAND_GSTIN,
    "brand_state": "MH",
    "entity_type": "private_limited",
    "prior_fy_turnover_inr": "25000000.00",
}


def _client_in(tmp: str) -> tuple[WorkspaceStore, TestClient]:
    store = WorkspaceStore(Path(tmp) / "ship_interactive.db")
    set_workspace_store(store)
    client = TestClient(app)
    resp = client.post("/api/v1/workspace/profile", json=PROFILE)
    if resp.status_code != 200:
        raise RuntimeError(resp.text)
    return store, client


def _scenario_gstr2b_near_match_confirm() -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as tmp:
        _store, client = _client_in(tmp)
        try:
            books_inv = "INV-TYPO-1"
            portal_inv = "INV-PORTAL-1"
            client.post(
                "/api/v1/workspace/bills/save",
                json={
                    "draft": {
                        "bill_id": "INT-NM-1",
                        "source": "pdf_digital",
                        "filename": "nm1.pdf",
                        "vendor_name": "Apex Packaging Pvt Ltd",
                        "vendor_gstin": VENDOR_GSTIN,
                        "vendor_state": "MH",
                        "place_of_supply": "MH",
                        "invoice_no": books_inv,
                        "invoice_date": "2026-12-09",
                        "hsn_or_sac": "481910",
                        "description": "Shipping boxes",
                        "category": "packaging_goods",
                        "currency": "INR",
                        "taxable_value": "10000.00",
                        "cgst": "900.00",
                        "sgst": "900.00",
                        "igst": "0.00",
                        "total_amount": "11800.00",
                        "buyer_gstin_on_bill": True,
                        "confidence": "0.96",
                        "founder_approved": True,
                    }
                },
            )
            g2b_json = json.dumps(
                {
                    "data": {
                        "rtnprd": "122026",
                        "gstin": BRAND_GSTIN,
                        "docdata": {
                            "b2b": [
                                {
                                    "ctin": VENDOR_GSTIN,
                                    "trdnm": "Apex Packaging Pvt Ltd",
                                    "inv": [
                                        {
                                            "inum": portal_inv,
                                            "dt": "09-12-2026",
                                            "val": 11800,
                                            "pos": "27",
                                            "itcavl": "Y",
                                            "items": [
                                                {
                                                    "num": 1,
                                                    "rt": 18,
                                                    "txval": 10000,
                                                    "igst": 0,
                                                    "cgst": 900,
                                                    "sgst": 900,
                                                    "cess": 0,
                                                }
                                            ],
                                        }
                                    ],
                                }
                            ]
                        },
                    }
                }
            )
            suggestion = GSTR2BNearMatchSuggestion(
                supplier_gstin=VENDOR_GSTIN,
                supplier_name="Apex Packaging Pvt Ltd",
                books_invoice_no=books_inv,
                gstr2b_invoice_no=portal_inv,
                books_invoice_date=date(2026, 12, 9),
                gstr2b_invoice_date=date(2026, 12, 9),
                date_diff_days=0,
                books_taxable=Decimal("10000.00"),
                gstr2b_taxable=Decimal("10000.00"),
                books_tax=Decimal("1800.00"),
                gstr2b_tax=Decimal("1800.00"),
                taxable_diff=Decimal("0.00"),
                total_diff=Decimal("0.00"),
                tax_diff=Decimal("0.00"),
                probability=Decimal("0.93"),
                reason="Same supplier GSTIN and amount.",
            )
            with patch(
                "src.api.routers.workspace.attach_gstr2b_near_match_suggestions",
                side_effect=lambda rec: rec.model_copy(
                    update={"near_match_suggestions": (suggestion,)}
                ),
            ):
                client.post("/api/v1/workspace/gstr2b/save", json={"gstr2b_json": g2b_json})

            inbox = client.get("/api/v1/founder/inbox").json()
            has_card = any(
                i.get("action_kind") == "confirm_gstr2b_near_match"
                for i in inbox.get("items", [])
            )
            r_conf = client.post(
                "/api/v1/workspace/gstr2b/near-match/confirm",
                json={
                    "supplier_gstin": VENDOR_GSTIN,
                    "books_invoice_no": books_inv,
                    "gstr2b_invoice_no": portal_inv,
                    "decision": "confirm",
                    "return_period": "122026",
                },
            )
            ws = r_conf.json().get("workspace", {})
            passed = (
                has_card
                and r_conf.status_code == 200
                and r_conf.json().get("safe_claimable_itc_table_4a5") == "1800.00"
                and ws.get("books_balanced") is True
            )
            return ScenarioOutcome(
                feature_id="F05",
                scenario_id="INT-GSTR2B-NEAR-MATCH",
                title="GSTR-2B 'Are these the same invoice?' links invoice number and unlocks ITC",
                passed=passed,
                safe_end_state=str(ws.get("safe_end_state", "needs_review")),
                books_balanced=bool(ws.get("books_balanced", False)),
                metrics={"unlocked_itc_inr": str(r_conf.json().get("safe_claimable_itc_table_4a5", "0.00"))},
                alerts=(),
                detail="Confirmed near-match linked bill to GSTR-2B and unlocked Rs 1,800 ITC.",
            )
        finally:
            set_workspace_store(None)


def _scenario_tds_warning_and_chat_actions() -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as tmp:
        _store, client = _client_in(tmp)
        try:
            client.post(
                "/api/v1/tds/register/entries",
                json={
                    "section": "194C",
                    "vendor_name": "Meta India",
                    "vendor_pan": "AABCM1234A",
                    "deductee_type": "company",
                    "invoice_no": "M-1",
                    "invoice_date": "2026-08-01",
                    "invoice_taxable_inr": "85000.00",
                },
            )
            r_pre = client.post(
                "/api/v1/tds/pre-pay-check",
                json={
                    "section": "194C",
                    "vendor_name": "Meta India",
                    "vendor_pan": "AABCM1234A",
                    "deductee_type": "company",
                    "invoice_date": "2026-12-10",
                    "invoice_taxable_inr": "20000.00",
                },
            )
            pre = r_pre.json()

            client.post(
                "/api/v1/workspace/bills/save",
                json={
                    "draft": {
                        "bill_id": "INT-ACT-1",
                        "source": "pdf_digital",
                        "filename": "act1.pdf",
                        "vendor_name": "Clean Box Supplier",
                        "vendor_gstin": VENDOR_GSTIN,
                        "vendor_state": "MH",
                        "place_of_supply": "MH",
                        "invoice_no": "ACT-001",
                        "invoice_date": "2026-12-10",
                        "received_on": date.today().isoformat(),
                        "hsn_or_sac": "481910",
                        "description": "Packaging cartons",
                        "category": "packaging_goods",
                        "currency": "INR",
                        "taxable_value": "5000.00",
                        "cgst": "450.00",
                        "sgst": "450.00",
                        "igst": "0.00",
                        "total_amount": "5900.00",
                        "buyer_gstin_on_bill": True,
                        "confidence": "0.84",
                        "founder_approved": False,
                    }
                },
            )
            r_chat_app = client.post(
                "/api/v1/founder/assist",
                json={"question": "Approve the 5 clean bills from today"},
            )
            r_chat_inv = client.post(
                "/api/v1/founder/assist",
                json={"question": "Create an invoice for Aarav Retail for 10 t-shirts at ₹999"},
            )
            ws_before = client.get("/api/v1/workspace/state").json()
            r_dash = client.get("/api/v1/workspace/monthly-dashboard?return_period=122026")
            dash = r_dash.json()
            passed = (
                pre.get("crosses_threshold_now") is True
                and r_chat_app.json().get("card_type") == "action_approve_bills"
                and ws_before.get("pending_approval_count") == 1
                and r_chat_inv.json().get("card_type") == "action_create_invoice"
                and len(dash.get("close_bar", {}).get("steps", [])) == 5
            )
            return ScenarioOutcome(
                feature_id="F06",
                scenario_id="INT-TDS-DASH-CHAT",
                title="TDS pre-pay threshold alert, 5-step close bar, and preview-only chat actions",
                passed=passed,
                safe_end_state="auto_verified" if passed else "needs_review",
                books_balanced=bool(ws_before.get("books_balanced", False)),
                metrics={
                    "prepay_tds": str(pre.get("calculation", {}).get("total_tds_payable", "0.00")),
                    "close_steps": len(dash.get("close_bar", {}).get("steps", [])),
                },
                alerts=(),
                detail="Verified TDS pre-pay warning, 5-step Monthly Close bar, and safe preview-only chat cards.",
            )
        finally:
            set_workspace_store(None)


SCENARIOS = [
    ("F05", _scenario_gstr2b_near_match_confirm),
    ("F06", _scenario_tds_warning_and_chat_actions),
]
