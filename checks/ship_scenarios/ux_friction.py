"""Ship-readiness acceptance scenarios for the Make it Super Easy & Fast pack."""

from __future__ import annotations

import io
import tempfile
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore

BRAND_GSTIN = "27AABCL1234C1Z4"
MH_VENDOR_GSTIN = "27AABCP3322K1ZI"
TODAY_PROFILE = {
    "brand_name": "Ship UX Scenarios Pvt Ltd",
    "brand_gstin": BRAND_GSTIN,
    "brand_state": "MH",
}


def _new_client(tmp: str) -> tuple[WorkspaceStore, TestClient]:
    store = WorkspaceStore(Path(tmp) / "ship_ux.db")
    set_workspace_store(store)
    client = TestClient(app)
    resp = client.post("/api/v1/workspace/profile", json=TODAY_PROFILE)
    if resp.status_code != 200:
        raise RuntimeError(resp.text)
    return store, client


def _make_simple_xlsx(sheet_name: str, rows: list[list[str]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "xl/workbook.xml",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            f'<sheets><sheet name="{sheet_name}" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        zf.writestr(
            "xl/_rels/workbook.xml.rels",
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            "</Relationships>",
        )
        parts = [
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>',
        ]
        for r_idx, row in enumerate(rows, start=1):
            parts.append(f'<row r="{r_idx}">')
            for c_idx, val in enumerate(row):
                col = chr(ord("A") + c_idx)
                esc = val.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
                parts.append(
                    f'<c r="{col}{r_idx}" t="inlineStr"><is><t>{esc}</t></is></c>'
                )
            parts.append("</row>")
        parts.append("</sheetData></worksheet>")
        zf.writestr("xl/worksheets/sheet1.xml", "".join(parts))
    return buf.getvalue()


def _scenario_direct_excel_upload() -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as tmp:
        _store, client = _new_client(tmp)
        try:
            shopify_xlsx = _make_simple_xlsx(
                "Orders",
                [
                    ["Name", "Financial Status", "Paid at", "Lineitem name", "Total"],
                    ["#SHP-UX1", "paid", "2026-12-05", "Kurta", "1499.00"],
                ],
            )
            r_conv = client.post(
                "/api/v1/files/spreadsheet-to-csv",
                files={"file": ("shopify.xlsx", shopify_xlsx, "application/octet-stream")},
            )
            hdfc_xlsx = _make_simple_xlsx(
                "Transactions",
                [
                    ["Date", "Narration", "Chq./Ref.No.", "Value Dt", "Withdrawal Amt.", "Deposit Amt.", "Closing Balance"],
                    ["05/12/2026", "NEFT RAZORPAY PAYOUT", "UTRUX261205", "05/12/2026", "", "12000.00", "112000.00"],
                ],
            )
            r_bank = client.post(
                "/api/v1/banking/upload-csv",
                data={"brand_name": "Ship UX Scenarios Pvt Ltd", "bank_name": "HDFC Bank", "opening_balance": "100000.00"},
                files={"file": ("hdfc.xlsx", hdfc_xlsx, "application/octet-stream")},
            )
            r_xls = client.post(
                "/api/v1/banking/upload-csv",
                files={"file": ("legacy.xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1abc", "application/vnd.ms-excel")},
            )
            bank_res = r_bank.json().get("result", {})
            passed = (
                r_conv.status_code == 200
                and "#SHP-UX1" in r_conv.json().get("csv_text", "")
                and r_bank.status_code in (200, 422)
                and bank_res.get("rows_processed") == 1
                and bank_res.get("books_balanced") is True
                and bank_res.get("computed_closing_balance") == "112000.00"
                and r_xls.status_code == 422
                and ".xlsx" in r_xls.json().get("error", "")
            )
            return ScenarioOutcome(
                feature_id="F02",
                scenario_id="UX-EXCEL-DIRECT",
                title="Direct Excel (.xlsx) Shopify conversion & HDFC bank import with legacy .xls guard",
                passed=passed,
                safe_end_state="auto_verified" if passed else "hard_integrity_block",
                books_balanced=passed,
                metrics={
                    "convert_status": r_conv.status_code,
                    "bank_status": r_bank.status_code,
                    "legacy_xls_status": r_xls.status_code,
                },
                alerts=(),
                detail=(
                    "Shopify .xlsx converted to CSV, HDFC .xlsx reconciled directly, legacy .xls rejected in plain English."
                    if passed
                    else f"Excel UX scenario failed: conv={r_conv.status_code} bank={r_bank.status_code} xls={r_xls.status_code}"
                ),
            )
        finally:
            set_workspace_store(None)


def _scenario_manual_bill_and_verified_edit_history() -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as tmp:
        _store, client = _new_client(tmp)
        try:
            r_cash = client.post(
                "/api/v1/workspace/bills/save",
                json={
                    "draft": {
                        "bill_id": "UX-CASH-1",
                        "source": "manual_entry",
                        "extractor_mode": "manual_entry",
                        "vendor_name": "Office Landlord",
                        "invoice_no": "RENT-12-26",
                        "invoice_date": "2026-12-02",
                        "taxable_value": "18000.00",
                        "total_amount": "18000.00",
                        "claim_credit": False,
                        "confidence": "1.00",
                        "founder_approved": True,
                    }
                },
            )
            r_gst = client.post(
                "/api/v1/workspace/bills/save",
                json={
                    "draft": {
                        "bill_id": "UX-GST-1",
                        "source": "manual_entry",
                        "extractor_mode": "manual_entry",
                        "vendor_name": "Box Makers",
                        "vendor_gstin": MH_VENDOR_GSTIN,
                        "invoice_no": "BM-12-01",
                        "invoice_date": "2026-12-04",
                        "hsn_or_sac": "4819",
                        "taxable_value": "1000.00",
                        "cgst": "90.00",
                        "sgst": "90.00",
                        "total_amount": "1180.00",
                        "confidence": "1.00",
                        "founder_approved": True,
                    }
                },
            )
            r_edit = client.post(
                "/api/v1/workspace/bills/UX-GST-1/approve",
                json={
                    "vendor_name": "Box Makers Pvt Ltd",
                    "taxable_value": "1500.00",
                    "cgst": "135.00",
                    "sgst": "135.00",
                    "total_amount": "1770.00",
                    "founder_approved": True,
                },
            )
            r_hist = client.get("/api/v1/workspace/bills/UX-GST-1/history")
            actions = [ev.get("action") for ev in r_hist.json().get("events", [])]
            ws = client.get("/api/v1/workspace/state").json()
            passed = (
                r_cash.status_code == 200
                and r_gst.status_code == 200
                and r_edit.status_code == 200
                and r_edit.json().get("bill", {}).get("eligible_goods_itc") == "270.00"
                and r_hist.status_code == 200
                and "bill_saved" in actions
                and "bill_edited" in actions
                and ws.get("books_balanced") is True
            )
            return ScenarioOutcome(
                feature_id="F04",
                scenario_id="UX-BILLS-POWER-HISTORY",
                title="Manual cash receipt, GST bill entry, and verified-bill edit with audit trail",
                passed=passed,
                safe_end_state=str(ws.get("safe_end_state", "auto_verified" if passed else "hard_integrity_block")),
                books_balanced=bool(ws.get("books_balanced", False)),
                metrics={
                    "updated_itc": r_edit.json().get("bill", {}).get("eligible_goods_itc", ""),
                    "history_events": len(actions),
                },
                alerts=(),
                detail=(
                    "Saved cash receipt and GST bill; edited verified bill updated ITC to Rs 270.00 and recorded bill_saved -> bill_edited history."
                    if passed
                    else f"Bills power scenario failed: cash={r_cash.status_code} edit={r_edit.status_code} actions={actions}"
                ),
            )
        finally:
            set_workspace_store(None)


def _scenario_todo_bulk_clean_approval() -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as tmp:
        _store, client = _new_client(tmp)
        try:
            drafts = [
                {
                    "bill_id": "UX-BLK-OK",
                    "source": "pdf_digital",
                    "extractor_mode": "gemini_vision",
                    "vendor_name": "Safe Fabrics Ltd",
                    "vendor_gstin": MH_VENDOR_GSTIN,
                    "invoice_no": "SF/11",
                    "invoice_date": "2026-12-05",
                    "hsn_or_sac": "6109",
                    "taxable_value": "1000.00",
                    "cgst": "25.00",
                    "sgst": "25.00",
                    "total_amount": "1050.00",
                    "confidence": "0.84",
                    "founder_approved": False,
                },
                {
                    "bill_id": "UX-BLK-MEAL",
                    "source": "pdf_digital",
                    "extractor_mode": "gemini_vision",
                    "vendor_name": "City Diner Restaurant",
                    "vendor_gstin": MH_VENDOR_GSTIN,
                    "invoice_no": "CD/22",
                    "invoice_date": "2026-12-05",
                    "hsn_or_sac": "996331",
                    "description": "Team lunch food",
                    "taxable_value": "1200.00",
                    "cgst": "30.00",
                    "sgst": "30.00",
                    "total_amount": "1260.00",
                    "confidence": "0.95",
                    "founder_approved": False,
                },
                {
                    "bill_id": "UX-BLK-AIFAIL",
                    "source": "pdf_digital",
                    "extractor_mode": "gemini_error_fallback",
                    "ai_note": "AI paused during read.",
                    "vendor_name": "Fallback Vendor",
                    "invoice_no": "FB/33",
                    "invoice_date": "2026-12-05",
                    "taxable_value": "400.00",
                    "total_amount": "400.00",
                    "claim_credit": False,
                    "confidence": "0.95",
                    "founder_approved": False,
                },
            ]
            for d in drafts:
                client.post("/api/v1/workspace/bills/save", json={"draft": d})

            inbox = client.get("/api/v1/founder/inbox").json()
            flags = {
                str(item.get("action_payload", {}).get("bill_id")): bool(
                    item.get("action_payload", {}).get("clean_approvable")
                )
                for item in inbox.get("items", [])
                if item.get("action_payload", {}).get("bill_id")
            }
            r_bulk = client.post("/api/v1/workspace/bills/approve-clean", json={})
            approved_ids = r_bulk.json().get("approved_bill_ids", [])
            ws = client.get("/api/v1/workspace/state").json()
            pending_ids = {b["bill_id"] for b in ws.get("pending_bills", [])}
            passed = (
                flags.get("UX-BLK-OK") is True
                and flags.get("UX-BLK-MEAL") is False
                and flags.get("UX-BLK-AIFAIL") is False
                and r_bulk.status_code == 200
                and approved_ids == ["UX-BLK-OK"]
                and {"UX-BLK-MEAL", "UX-BLK-AIFAIL"}.issubset(pending_ids)
                and ws.get("books_balanced") is True
            )
            return ScenarioOutcome(
                feature_id="F04",
                scenario_id="UX-TODO-BULK-CLEAN",
                title="Bulk approve-clean approves safe bills while holding Sec 17(5) and failed-AI bills",
                passed=passed,
                safe_end_state=str(ws.get("safe_end_state", "auto_verified" if passed else "hard_integrity_block")),
                books_balanced=bool(ws.get("books_balanced", False)),
                metrics={"approved_count": len(approved_ids), "pending_after": len(pending_ids)},
                alerts=(),
                detail=(
                    "Approved only UX-BLK-OK cleanly while keeping Sec 17(5) meal and failed-AI bill in To-Do."
                    if passed
                    else f"Bulk clean scenario failed: flags={flags} approved={approved_ids} pending={pending_ids}"
                ),
            )
        finally:
            set_workspace_store(None)


SCENARIOS = [
    ("F02", _scenario_direct_excel_upload),
    ("F04", _scenario_manual_bill_and_verified_edit_history),
    ("F04", _scenario_todo_bulk_clean_approval),
]
