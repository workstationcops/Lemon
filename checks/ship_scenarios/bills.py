"""Ship-readiness acceptance scenarios for F04 purchase bills (Sprint B1)."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore

BRAND_GSTIN = "27AABCL1234C1Z4"
MH_VENDOR_GSTIN = "27AABCP3322K1ZI"
TODAY_PROFILE = {
    "brand_name": "Ship Scenarios Pvt Ltd",
    "brand_gstin": BRAND_GSTIN,
    "brand_state": "MH",
}


def _new_client(tmp: str) -> tuple[WorkspaceStore, TestClient]:
    store = WorkspaceStore(Path(tmp) / "ship_scenarios.db")
    set_workspace_store(store)
    client = TestClient(app)
    profile_resp = client.post("/api/v1/workspace/profile", json=TODAY_PROFILE)
    if profile_resp.status_code != 200:
        raise RuntimeError(profile_resp.text)
    return store, client


def _draft(
    *,
    bill_id: str,
    vendor_name: str,
    invoice_no: str,
    invoice_date: str,
    taxable_value: str,
    cgst: str,
    sgst: str,
    total_amount: str,
    vendor_gstin: str = "",
    hsn_or_sac: str = "",
    founder_approved: bool = True,
) -> dict[str, object]:
    return {
        "bill_id": bill_id,
        "vendor_name": vendor_name,
        "vendor_gstin": vendor_gstin,
        "invoice_no": invoice_no,
        "invoice_date": invoice_date,
        "hsn_or_sac": hsn_or_sac,
        "taxable_value": taxable_value,
        "cgst": cgst,
        "sgst": sgst,
        "igst": "0.00",
        "total_amount": total_amount,
        "confidence": "0.98",
        "founder_approved": founder_approved,
    }


def _scenario_rounding_and_goa_hotel() -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as tmp:
        store, client = _new_client(tmp)
        try:
            r_round = client.post(
                "/api/v1/workspace/bills/save",
                json={
                    "draft": _draft(
                        bill_id="SHIP-ROUND",
                        vendor_name="Test Vendor Pvt Ltd",
                        vendor_gstin=MH_VENDOR_GSTIN,
                        invoice_no="TV/ROUND/1",
                        invoice_date="2026-12-05",
                        hsn_or_sac="6109",
                        taxable_value="1124.19",
                        cgst="28.11",
                        sgst="28.11",
                        total_amount="1180.00",
                    )
                },
            )
            round_body = r_round.json()
            round_bill = round_body.get("bill", {})

            r_goa_save = client.post(
                "/api/v1/workspace/bills/save",
                json={
                    "draft": _draft(
                        bill_id="SHIP-GOA",
                        vendor_name="Goa Beach Hotel",
                        vendor_gstin="30AABCF1234C1ZN",
                        invoice_no="GBH/1",
                        invoice_date="2026-12-05",
                        hsn_or_sac="996311",
                        taxable_value="4000.00",
                        cgst="360.00",
                        sgst="360.00",
                        total_amount="4720.00",
                        founder_approved=False,
                    )
                },
            )
            r_goa_approve = client.post(
                "/api/v1/workspace/bills/SHIP-GOA/approve",
                json={"founder_approved": True},
            )
            goa_bill = r_goa_approve.json().get("bill", {})
            ws = client.get("/api/v1/workspace/state").json()
            passed = (
                r_round.status_code == 200
                and round_bill.get("safe_end_state") == "auto_verified"
                and round_bill.get("rounding_diff") == "-0.41"
                and round_bill.get("eligible_goods_itc") == "56.22"
                and r_goa_save.status_code == 422
                and r_goa_approve.status_code == 200
                and goa_bill.get("safe_end_state") == "auto_verified"
                and goa_bill.get("blocked_itc") == "720.00"
                and goa_bill.get("eligible_goods_itc") == "0.00"
                and goa_bill.get("itc_block_reason") == "other_state"
                and goa_bill.get("posted_to_ledger") is True
                and ws.get("books_balanced") is True
            )
            return ScenarioOutcome(
                feature_id="F04",
                scenario_id="B1-ROUNDING-GOA",
                title="Tally round-off bill & approved Goa hotel book cleanly with zero wrong credit",
                passed=passed,
                safe_end_state=str(
                    ws.get(
                        "safe_end_state",
                        "auto_verified" if passed else "hard_integrity_block",
                    )
                ),
                books_balanced=bool(ws.get("books_balanced", False)),
                metrics={
                    "rounding_diff": round_bill.get("rounding_diff", ""),
                    "rounding_goods_itc": round_bill.get("eligible_goods_itc", ""),
                    "goa_blocked_itc": goa_bill.get("blocked_itc", ""),
                    "goa_total": goa_bill.get("total_amount", ""),
                },
                alerts=(),
                detail=(
                    "Saved Rs 1,180.00 rounded invoice auto-verified with Rs 56.22 ITC; "
                    "Goa hotel blocked Rs 720.00 other-state credit and booked Rs 4,720.00 expense on approval."
                    if passed
                    else f"Rounding/Goa hotel scenario failed: round={r_round.status_code} goa={r_goa_approve.status_code}"
                ),
            )
        finally:
            set_workspace_store(None)


def _scenario_domestic_rcm_to_gstr3b() -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as tmp:
        _store, client = _new_client(tmp)
        try:
            lawyer = _draft(
                bill_id="SHIP-LAWYER",
                vendor_name="Adv. R. Mehta",
                invoice_no="ARM/1",
                invoice_date="2026-12-05",
                hsn_or_sac="998211",
                taxable_value="50000.00",
                cgst="0.00",
                sgst="0.00",
                total_amount="50000.00",
            )
            landlord = _draft(
                bill_id="SHIP-LANDLORD",
                vendor_name="Suresh Patil (landlord)",
                invoice_no="SP/1",
                invoice_date="2026-12-05",
                hsn_or_sac="997212",
                taxable_value="60000.00",
                cgst="0.00",
                sgst="0.00",
                total_amount="60000.00",
            )
            gta = _draft(
                bill_id="SHIP-GTA",
                vendor_name="Sharma Roadlines",
                vendor_gstin=MH_VENDOR_GSTIN,
                invoice_no="SR/1",
                invoice_date="2026-12-05",
                hsn_or_sac="996791",
                taxable_value="20000.00",
                cgst="0.00",
                sgst="0.00",
                total_amount="20000.00",
            )
            responses = [
                client.post(
                    "/api/v1/workspace/bills/save",
                    json={"draft": draft},
                )
                for draft in (lawyer, landlord, gta)
            ]
            bills = [r.json().get("bill", {}) for r in responses]
            filing_resp = client.post(
                "/api/v1/filing/prepare/122026",
                json={"as_of_date": "2027-01-05"},
            )
            filing = filing_resp.json()
            isup = filing.get("gstr3b_payload", {}).get("sup_details", {}).get("isup_rev", {})
            ws = client.get("/api/v1/workspace/state").json()
            passed = (
                all(r.status_code == 200 for r in responses)
                and bills[0].get("rcm_kind") == "legal_services"
                and bills[0].get("rcm_cgst_payable") == "4500.00"
                and bills[0].get("rcm_sgst_payable") == "4500.00"
                and bills[1].get("rcm_kind") == "commercial_rent"
                and bills[1].get("rcm_cgst_payable") == "5400.00"
                and bills[1].get("rcm_sgst_payable") == "5400.00"
                and bills[2].get("rcm_kind") == "goods_transport"
                and bills[2].get("rcm_cgst_payable") == "500.00"
                and bills[2].get("rcm_sgst_payable") == "500.00"
                and filing.get("rcm_cgst") == "10400.00"
                and filing.get("rcm_sgst") == "10400.00"
                and filing.get("rcm_igst") == "0.00"
                and isup.get("camt") == "10400.00"
                and isup.get("samt") == "10400.00"
                and isup.get("iamt") == "0.00"
                and isup.get("txval") == "130000.00"
                and ws.get("books_balanced") is True
            )
            return ScenarioOutcome(
                feature_id="F04",
                scenario_id="B1-DOMESTIC-RCM-3B",
                title="Lawyer, landlord & GTA reverse-charge reach GSTR-3B Table 3.1(d) exactly once",
                passed=passed,
                safe_end_state=str(
                    ws.get(
                        "safe_end_state",
                        "auto_verified" if passed else "needs_review",
                    )
                ),
                books_balanced=bool(ws.get("books_balanced", False)),
                metrics={
                    "rcm_taxable": filing.get("rcm_taxable_value", ""),
                    "rcm_cgst": filing.get("rcm_cgst", ""),
                    "rcm_sgst": filing.get("rcm_sgst", ""),
                    "rcm_igst": filing.get("rcm_igst", ""),
                    "gstr3b_isup_rev_cgst": isup.get("camt", ""),
                    "gstr3b_isup_rev_sgst": isup.get("samt", ""),
                },
                alerts=(),
                detail=(
                    "Legal Rs 9,000 + commercial rent Rs 10,800 + GTA Rs 1,000 = Table 3.1(d) "
                    "CGST Rs 10,400 / SGST Rs 10,400 on Rs 1,30,000 taxable."
                    if passed
                    else f"Domestic RCM filing failed: status={filing_resp.status_code} body={json.dumps(filing)[:300]}"
                ),
            )
        finally:
            set_workspace_store(None)


def _scenario_late_and_future_bills() -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as tmp:
        _store, client = _new_client(tmp)
        try:
            r_late = client.post(
                "/api/v1/workspace/bills/save",
                json={
                    "draft": _draft(
                        bill_id="SHIP-LATE",
                        vendor_name="Test Vendor Pvt Ltd",
                        vendor_gstin=MH_VENDOR_GSTIN,
                        invoice_no="TV/LATE/1",
                        invoice_date="2021-08-10",
                        hsn_or_sac="6109",
                        taxable_value="1000.00",
                        cgst="25.00",
                        sgst="25.00",
                        total_amount="1050.00",
                    )
                },
            )
            late_bill = r_late.json().get("bill", {})
            r_future = client.post(
                "/api/v1/workspace/bills/save",
                json={
                    "draft": _draft(
                        bill_id="SHIP-FUTURE",
                        vendor_name="Test Vendor Pvt Ltd",
                        vendor_gstin=MH_VENDOR_GSTIN,
                        invoice_no="TV/FUT/1",
                        invoice_date="2027-12-05",
                        hsn_or_sac="6109",
                        taxable_value="1000.00",
                        cgst="25.00",
                        sgst="25.00",
                        total_amount="1050.00",
                    )
                },
            )
            future_body = r_future.json()
            future_bill = future_body.get("bill", {})
            ws = client.get("/api/v1/workspace/state").json()
            passed = (
                r_late.status_code == 200
                and late_bill.get("safe_end_state") == "auto_verified"
                and late_bill.get("itc_block_reason") == "time_barred"
                and late_bill.get("blocked_itc") == "50.00"
                and late_bill.get("eligible_goods_itc") == "0.00"
                and late_bill.get("itc_claim_deadline") == "2022-11-30"
                and r_future.status_code == 422
                and future_bill.get("safe_end_state") == "hard_integrity_block"
                and future_bill.get("posted_to_ledger") is False
                and "FUTURE_INVOICE_DATE"
                in {e.get("code") for e in future_bill.get("exceptions", [])}
                and ws.get("books_balanced") is True
            )
            return ScenarioOutcome(
                feature_id="F04",
                scenario_id="B1-LATE-FUTURE",
                title="Time-barred 2021 bill gets zero credit & 2027 future bill is hard-blocked",
                passed=passed,
                safe_end_state=str(
                    ws.get(
                        "safe_end_state",
                        "auto_verified" if passed else "hard_integrity_block",
                    )
                ),
                books_balanced=bool(ws.get("books_balanced", False)),
                metrics={
                    "late_deadline": late_bill.get("itc_claim_deadline", ""),
                    "late_blocked_itc": late_bill.get("blocked_itc", ""),
                    "late_goods_itc": late_bill.get("eligible_goods_itc", ""),
                    "future_http": r_future.status_code,
                    "future_posted": future_bill.get("posted_to_ledger"),
                },
                alerts=tuple(
                    e.get("narration", "")
                    for e in future_bill.get("exceptions", [])
                    if e.get("code") == "FUTURE_INVOICE_DATE"
                ),
                detail=(
                    "2021 bill approved as plain Rs 1,050.00 expense with Sec 16(4) deadline 2022-11-30; "
                    "2027 future date hard-blocked and never booked."
                    if passed
                    else f"Late/future scenario failed: late={r_late.status_code} future={r_future.status_code}"
                ),
            )
        finally:
            set_workspace_store(None)


SCENARIOS = [
    ("F04", _scenario_rounding_and_goa_hotel),
    ("F04", _scenario_domestic_rcm_to_gstr3b),
    ("F04", _scenario_late_and_future_bills),
]
