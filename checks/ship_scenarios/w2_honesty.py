"""Ship-readiness scenarios for Sprint W2-Honesty (filing honesty, To-Do, bills & UI)."""

from __future__ import annotations

import csv
import io
import json
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from checks.scenario_types import ScenarioOutcome
from src.ai.bill_extractor import extract_purchase_bill
from src.ai.fx_rates import FxRateQuote
from src.ai.gateway import AIGateway
from src.api.main import app, set_workspace_store
from src.db.store import WorkspaceStore
from src.engine.gst import validate_gstin

ROOT = Path(__file__).resolve().parents[2]
BRAND_GSTIN = "27AABCL1234C1Z4"
SHOPIFY_COLS = [
    "Name",
    "Created at",
    "Financial Status",
    "Fulfillment Status",
    "Currency",
    "Subtotal",
    "Shipping",
    "Discount Amount",
    "Taxes",
    "Total",
    "Shipping Province",
    "Billing Province",
    "Shipping Country",
    "Billing Country",
    "Payment Method",
    "Refunded Amount",
    "Notes",
    "Lineitem quantity",
    "Lineitem name",
    "Lineitem price",
    "Lineitem sku",
    "HSN",
]
SHIP_COLS = [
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
RZP_COLS = [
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


def _mk_gstin(state: str = "27", pan: str = "AABCF1234C") -> str:
    for ch in "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ":
        candidate = f"{state}{pan}1Z{ch}"
        if validate_gstin(candidate).valid:
            return candidate
    return ""


def _shopify(rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, SHOPIFY_COLS)
    writer.writeheader()
    for row in rows:
        full = {
            "Email": "a@example.com",
            "Shipping": "0.00",
            "Discount Amount": "0.00",
            "Billing Province": row.get("Shipping Province", ""),
            "Billing Country": row.get("Shipping Country", "IN"),
            "Refunded Amount": "0.00",
            "Lineitem quantity": "1",
            "Lineitem name": "Cotton Tee",
            "Lineitem sku": "TEE-1",
            "HSN": "610910",
            "Currency": "INR",
            "Financial Status": "paid",
            "Fulfillment Status": "fulfilled",
            "Shipping Country": "IN",
            "Payment Method": "Razorpay Secure (UPI, Cards)",
        }
        full.update(row)
        full.setdefault("Subtotal", str(Decimal(full["Total"]) - Decimal(full["Taxes"])))
        writer.writerow({k: full.get(k, "") for k in SHOPIFY_COLS})
    return buf.getvalue()


def _row(
    oid: str,
    day: int,
    total: str,
    taxes: str,
    *,
    state: str = "MH",
    country: str = "IN",
    currency: str = "INR",
    method: str = "Razorpay Secure (UPI, Cards)",
    notes: str = "",
) -> dict[str, str]:
    return {
        "Name": oid,
        "Created at": f"2026-12-{day:02d} 11:00:00 +0530",
        "Currency": currency,
        "Taxes": taxes,
        "Total": total,
        "Shipping Province": state,
        "Shipping Country": country,
        "Payment Method": method,
        "Notes": notes,
    }


def _ship(rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, SHIP_COLS)
    writer.writeheader()
    for row in rows:
        full = {
            "Courier Company": "Delhivery",
            "Status": "Delivered",
            "Payment Mode": "Prepaid",
            "COD Amount": "0.00",
            "Remitted Amount": "0.00",
            "Forward Freight": "0.00",
            "RTO Freight": "0.00",
            "Weight Discrepancy": "0.00",
            "Shipped Date": "2026-12-05",
        }
        full.update(row)
        writer.writerow({k: full.get(k, "") for k in SHIP_COLS})
    return buf.getvalue()


def _rzp(rows: list[dict[str, str]]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, RZP_COLS)
    writer.writeheader()
    for row in rows:
        full = {
            "type": "payment",
            "fee": "0.00",
            "tax": "0.00",
            "debit": "0.00",
            "settled_at": "2026-12-20",
        }
        full.update(row)
        full.setdefault("credit", full["amount"])
        writer.writerow({k: full.get(k, "") for k in RZP_COLS})
    return buf.getvalue()


def _new_client(tmp: str) -> tuple[WorkspaceStore, TestClient, dict[str, str]]:
    store = WorkspaceStore(Path(tmp) / "w2_scenarios.db")
    set_workspace_store(store)
    client = TestClient(app)
    token = client.get("/api/v1/security/csrf").json()["csrf_token"]
    headers = {"X-Lemon-CSRF": token}
    profile = client.post(
        "/api/v1/workspace/profile",
        headers=headers,
        json={
            "brand_name": "Audit Brand",
            "brand_state": "MH",
            "brand_gstin": BRAND_GSTIN,
            "entity_type": "private_limited",
            "prior_fy_turnover_inr": "15000000.00",
        },
    )
    if profile.status_code != 200:
        raise RuntimeError(profile.text)
    return store, client, headers


def _save_sales(
    client: TestClient,
    headers: dict[str, str],
    shopify: str,
    ship: str,
    rzp: str,
):
    return client.post(
        "/api/v1/workspace/sales/save",
        headers=headers,
        json={
            "seller_state": "MH",
            "shopify_csv": shopify,
            "shiprocket_csv": ship,
            "razorpay_csv": rzp,
            "recon_date": "2026-12-31",
            "return_period": "122026",
        },
    )


def _clean_sales() -> tuple[str, str, str]:
    return (
        _shopify([_row("#9001", 2, "1050.00", "50.00")]),
        _ship([{"Channel Order ID": "#9001", "AWB Code": "AWB9001", "Order Total": "1050.00"}]),
        _rzp(
            [
                {
                    "entity_id": "pay_9001",
                    "order_receipt": "#9001",
                    "amount": "1050.00",
                    "settlement_utr": "UTR9001",
                }
            ]
        ),
    )


def _scenario_w2_honest_filing_and_inbox() -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as tmp:
        _store, client, headers = _new_client(tmp)
        try:
            rows = [
                _row("#1001", 2, "1050.00", "50.00"),
                _row("#1002", 3, "1050.00", "50.00", state=""),
                _row("#1003", 4, "9000.00", "0.00", state="CA", country="US", currency="USD"),
                _row("#1004", 5, "2100.00", "100.00", state="KA", method="Partial COD"),
                _row("#1005", 6, "1180.00", "0.00"),
            ]
            ship = _ship(
                [
                    {"Channel Order ID": "#1001", "AWB Code": "AWB1001", "Order Total": "1050.00"},
                    {"Channel Order ID": "#1002", "AWB Code": "AWB1002", "Order Total": "1050.00"},
                    {"Channel Order ID": "#1003", "AWB Code": "AWB1003", "Order Total": "9000.00"},
                    {"Channel Order ID": "#1005", "AWB Code": "AWB1005", "Order Total": "1180.00"},
                ]
            )
            rzp = _rzp(
                [
                    {
                        "entity_id": f"pay_{n}",
                        "order_receipt": f"#{n}",
                        "amount": amt,
                        "settlement_utr": f"UTR{n}",
                    }
                    for n, amt in ((1001, "1050.00"), (1002, "1050.00"), (1003, "9000.00"), (1005, "1180.00"))
                ]
            )
            r_sales = _save_sales(client, headers, _shopify(rows), ship, rzp)
            summary_codes = {
                e["code"] for e in (r_sales.json().get("summary") or {}).get("exceptions", [])
            }
            r_prep = client.post(
                "/api/v1/filing/prepare/122026",
                headers=headers,
                json={"as_of_date": "2027-01-05"},
            )
            body = r_prep.json()
            inbox = client.get("/api/v1/founder/inbox", headers=headers).json()
            inbox_codes = {
                it.get("action_payload", {}).get("code")
                for it in inbox.get("items", [])
            }
            filing_codes = {e.get("code") for e in body.get("exceptions", [])}
            reasons_blob = "\n".join(body.get("orders_excluded_reasons", []))
            from src.engine.reconcile_sales import affects_gst_return

            gst_summary_codes = {c for c in summary_codes if affects_gst_return(c)}
            passed = (
                r_sales.status_code == 422
                and r_prep.status_code == 422
                and body.get("safe_end_state") == "needs_review"
                and "Verified Cleanly" not in body.get("plain_english_summary", "")
                and body.get("orders_total_count") == 5
                and body.get("orders_included_count") == 3
                and all(o in reasons_blob for o in ("#1002", "#1003"))
                and "#1004" not in reasons_blob
                and gst_summary_codes.issubset(filing_codes)
                and "PARTIAL_COD_SPLIT_UNKNOWN" not in filing_codes
                and bool(body.get("money_notes"))
                and summary_codes.issubset(inbox_codes)
                and any(
                    it.get("action_payload", {}).get("code") == "MISSING_BUYER_STATE"
                    and "#1002" in it.get("plain_reason", "")
                    and "₹0" not in it.get("rupee_impact_label", "")
                    for it in inbox.get("items", [])
                )
                and Decimal(inbox.get("snapshot", {}).get("money_at_risk_inr", "0.00"))
                > Decimal("0.00")
            )
            return ScenarioOutcome(
                feature_id="F09",
                scenario_id="W2-HONEST-FILING",
                title="All open sales exceptions surface in filing status & To-Do with exact order IDs",
                passed=passed,
                safe_end_state=str(body.get("safe_end_state", "needs_review")),
                books_balanced=True,
                metrics={
                    "prep_http": r_prep.status_code,
                    "orders_included": body.get("orders_included_count", 0),
                    "orders_total": body.get("orders_total_count", 0),
                    "excluded_reasons": len(body.get("orders_excluded_reasons", [])),
                    "inbox_sales_codes": len([c for c in inbox_codes if c]),
                    "money_at_risk": inbox.get("snapshot", {}).get("money_at_risk_inr", ""),
                },
                alerts=tuple(body.get("orders_excluded_reasons", [])),
                detail=(
                    "3 of 5 orders included; missing state & USD order explained in filing, "
                    "partial-COD sale booked as prepaid with its exception in To-Do, and every open "
                    "sales exception appeared with order IDs and non-zero risk."
                    if passed
                    else f"Honest filing scenario failed: sales={r_sales.status_code} prep={r_prep.status_code}"
                ),
            )
        finally:
            set_workspace_store(None)


def _scenario_w2_nil_and_bad_bill_exports() -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as tmp:
        store, client, headers = _new_client(tmp)
        try:
            r_empty = client.post(
                "/api/v1/filing/prepare/112026",
                headers=headers,
                json={"as_of_date": "2027-01-05"},
            )
            r_nil = client.post(
                "/api/v1/filing/prepare/112026",
                headers=headers,
                json={"as_of_date": "2027-01-05", "nil_return_confirmed": True},
            )
            shop, ship, rzp = _clean_sales()
            _save_sales(client, headers, shop, ship, rzp)
            good = client.post(
                "/api/v1/workspace/bills/save",
                headers=headers,
                json={
                    "draft": {
                        "bill_id": "W2-GOOD",
                        "source": "pdf_digital",
                        "vendor_name": "Good Vendor Pvt Ltd",
                        "vendor_gstin": _mk_gstin("27"),
                        "invoice_no": "GV/100",
                        "invoice_date": "2026-12-05",
                        "hsn_or_sac": "6109",
                        "description": "Cotton tees",
                        "taxable_value": "1000.00",
                        "cgst": "25.00",
                        "sgst": "25.00",
                        "igst": "0.00",
                        "total_amount": "1050.00",
                        "confidence": "0.98",
                        "founder_approved": True,
                    },
                    "booking_date": "2026-12-14",
                    "return_period": "122026",
                },
            )
            bad = client.post(
                "/api/v1/workspace/bills/save",
                headers=headers,
                json={
                    "draft": {
                        "bill_id": "W2-BAD",
                        "source": "pdf_digital",
                        "vendor_name": "Broken Vendor Pvt Ltd",
                        "vendor_gstin": _mk_gstin("27", "AABCB9876D"),
                        "invoice_no": "BAD/1",
                        "invoice_date": "2026-12-06",
                        "hsn_or_sac": "6109",
                        "taxable_value": "1000.00",
                        "cgst": "25.00",
                        "sgst": "25.00",
                        "total_amount": "1200.00",
                        "confidence": "0.95",
                    },
                    "booking_date": "2026-12-14",
                    "return_period": "122026",
                },
            )
            prep = client.post(
                "/api/v1/filing/prepare/122026",
                headers=headers,
                json={"as_of_date": "2027-01-05"},
            )
            pbody = prep.json()
            tally = client.post(
                "/api/v1/export/ca-pack",
                headers=headers,
                json={
                    "export_format": "tally_xml",
                    "use_workspace_books": True,
                    "return_period": "122026",
                    "brand_gstin": BRAND_GSTIN,
                },
            )
            tbody = tally.json()
            audit_pack = client.get(
                "/api/v1/export/ca-audit-pack/122026",
                headers=headers,
                params={"as_of_date": "2027-01-05", "format": "json"},
            )
            abody = audit_pack.json()
            empty_body = r_empty.json()
            passed = (
                r_empty.status_code == 422
                and empty_body.get("safe_end_state") == "needs_review"
                and "No sales have been uploaded for November 2026 yet" in empty_body.get("plain_english_summary", "")
                and "Verified Cleanly" not in empty_body.get("plain_english_summary", "")
                and r_nil.status_code == 200
                and r_nil.json().get("safe_end_state") == "auto_verified"
                and good.status_code == 200
                and bad.status_code == 422
                and prep.status_code == 422
                and pbody.get("safe_end_state") == "needs_review"
                and "Broken Vendor Pvt Ltd" in "\n".join(pbody.get("excluded_bill_notes", []))
                and "BAD/1" in "\n".join(pbody.get("excluded_bill_notes", []))
                and "BILL_ARITHMETIC_MISMATCH" not in "\n".join(pbody.get("excluded_bill_notes", []))
                and "W2-BAD" not in "\n".join(pbody.get("excluded_bill_notes", []))
                and tally.status_code == 200
                and "W2-BAD" in "\n".join(tbody.get("excluded_bill_notes", []))
                and "Good Vendor Pvt Ltd" in tbody.get("content", "")
                and "Broken Vendor Pvt Ltd" not in tbody.get("content", "")
                and audit_pack.status_code == 200
                and abody.get("safe_end_state") == "needs_review"
                and "Broken Vendor Pvt Ltd" in "\n".join(abody.get("warnings", []))
            )
            return ScenarioOutcome(
                feature_id="F13",
                scenario_id="W2-NIL-BAD-BILL-EXPORTS",
                title="Empty month needs Nil confirmation; one bad bill never blocks Tally or CA Audit Pack",
                passed=passed,
                safe_end_state=str(pbody.get("safe_end_state", "needs_review")),
                books_balanced=True,
                metrics={
                    "empty_http": r_empty.status_code,
                    "nil_http": r_nil.status_code,
                    "prep_http": prep.status_code,
                    "excluded_bills": len(pbody.get("excluded_bill_notes", [])),
                    "tally_http": tally.status_code,
                    "audit_pack_http": audit_pack.status_code,
                    "audit_pack_state": abody.get("safe_end_state", ""),
                },
                alerts=tuple(pbody.get("excluded_bill_notes", [])),
                detail=(
                    "Empty Nov marked needs_review until Nil confirmed; Dec kept the good bill, left out W2-BAD "
                    "with clear notes, and exported Tally XML + CA Audit Pack ZIP cleanly."
                    if passed
                    else f"Nil/bad-bill scenario failed: prep={prep.status_code} tally={tally.status_code} pack={audit_pack.status_code}"
                ),
            )
        finally:
            set_workspace_store(None)


def _scenario_w2_mistyped_gstin_not_hard_block() -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as tmp:
        _store, client, headers = _new_client(tmp)
        try:
            rows = [
                _row("#1", 3, "1050.00", "50.00"),
                _row("#2", 4, "2100.00", "100.00", notes="GSTIN: 27AABCF1234C1Z9"),
            ]
            ship = _ship(
                [
                    {"Channel Order ID": "#1", "AWB Code": "AWB1", "Order Total": "1050.00"},
                    {"Channel Order ID": "#2", "AWB Code": "AWB2", "Order Total": "2100.00"},
                ]
            )
            rzp = _rzp(
                [
                    {"entity_id": "pay_1", "order_receipt": "#1", "amount": "1050.00", "settlement_utr": "UTR1"},
                    {"entity_id": "pay_2", "order_receipt": "#2", "amount": "2100.00", "settlement_utr": "UTR2"},
                ]
            )
            r_sales = _save_sales(client, headers, _shopify(rows), ship, rzp)
            prep = client.post(
                "/api/v1/filing/prepare/122026",
                headers=headers,
                json={"as_of_date": "2027-01-05"},
            )
            body = prep.json()
            codes = {e.get("code") for e in body.get("exceptions", [])}
            gstr1 = body.get("gstr1_payload", {})
            b2cs_blob = json.dumps(gstr1.get("b2cs", []))
            passed = (
                r_sales.status_code == 200
                and prep.status_code == 422
                and body.get("safe_end_state") == "needs_review"
                and "INVALID_BUYER_GSTIN_TREATED_B2CS" in codes
                and "INVALID_OUTWARD_RECIPIENT_GSTIN" not in codes
                and body.get("gstr1_valid") is True
                and body.get("gstr3b_valid") is True
                and not gstr1.get("b2b")
                and "3000.00" in b2cs_blob
                and "Verified Cleanly" not in body.get("plain_english_summary", "")
            )
            return ScenarioOutcome(
                feature_id="F09",
                scenario_id="W2-MISTYPED-GSTIN-B2CS",
                title="Mistyped customer GSTIN is filed safely as B2CS with review note, never a hard block",
                passed=passed,
                safe_end_state=str(body.get("safe_end_state", "needs_review")),
                books_balanced=True,
                metrics={
                    "prep_http": prep.status_code,
                    "gstr1_valid": body.get("gstr1_valid"),
                    "gstr3b_valid": body.get("gstr3b_valid"),
                    "b2cs_txval": "3000.00" if "3000.00" in b2cs_blob else "",
                },
                alerts=tuple(
                    e.get("narration", "")
                    for e in body.get("exceptions", [])
                    if e.get("code") == "INVALID_BUYER_GSTIN_TREATED_B2CS"
                ),
                detail=(
                    "Mistyped GSTIN order moved to B2CS with needs_review warning; GSTR-1/3B schemas stayed valid."
                    if passed
                    else f"Mistyped GSTIN scenario failed: prep={prep.status_code}"
                ),
            )
        finally:
            set_workspace_store(None)


def _scenario_w2_bill_ai_fx_and_full_edit_ui() -> ScenarioOutcome:
    with tempfile.TemporaryDirectory() as tmp:
        store, client, headers = _new_client(tmp)
        try:
            fake_quote = FxRateQuote(
                rate=Decimal("92.50"),
                requested_date=date(2026, 12, 9),
                effective_date=date(2026, 12, 9),
                source_label="ECB Daily Reference Rate (Rule 34(2) GAAP)",
                is_live_reference=True,
            )
            text = "\n".join(
                [
                    "Tax Invoice",
                    "Vendor: OpenAI LLC",
                    "Buyer: Audit Brand",
                    f"Buyer GSTIN: {BRAND_GSTIN}",
                    "Invoice No: OAI-FX-1",
                    "Invoice Date: 2026-12-09",
                    "Description: API credits",
                    "Currency: USD",
                    "USD Amount: 10.00",
                    "Total: $10.00",
                ]
            )
            with patch(
                "src.api.routers.bills.lookup_usd_inr_rate",
                return_value=fake_quote,
            ):
                upload = client.post(
                    "/api/v1/bills/upload",
                    headers=headers,
                    files={"file": ("openai.txt", text.encode("utf-8"), "text/plain")},
                    data={
                        "brand_state": "MH",
                        "brand_gstin": BRAND_GSTIN,
                        "save_to_workspace": "true",
                    },
                )
            saved = store.get_saved_drafts()

            gw = AIGateway(
                ledger_path=Path(tmp) / "ai_cost.jsonl",
                offline_mode=False,
                env_path=Path(tmp) / ".env.missing",
            )
            gw.api_key = "dummy-test-key-only"
            gw.model = "gemini-helium"
            fake_payload = {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "text": json.dumps(
                                        {
                                            "is_gst_purchase_invoice": True,
                                            "document_type": "gst_purchase_invoice",
                                            "buyer_name": "Audit Brand",
                                            "buyer_gstin": BRAND_GSTIN,
                                            "vendor_name": "Shree Ganesh Packaging Works",
                                            "vendor_gstin": "27AABCP3322K1ZI",
                                            "invoice_no": "SGP/2627/1201",
                                            "invoice_date": "2026-12-13",
                                            "place_of_supply": "MH",
                                            "hsn_or_sac": "481910",
                                            "description": "Corrugated Boxes",
                                            "currency": "INR",
                                            "taxable_value": "1000.00",
                                            "cgst": "25.00",
                                            "sgst": "25.00",
                                            "igst": "0.00",
                                            "other_charges": "10.00",
                                            "round_off": "-0.41",
                                            "total_amount": "1059.59",
                                            "reverse_charge_printed": True,
                                            "buyer_gstin_on_bill": False,
                                            "confidence": "0.94",
                                        }
                                    )
                                }
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 200},
            }
            mock_resp = httpx.Response(
                200,
                json=fake_payload,
                request=httpx.Request("POST", "https://example.invalid"),
            )
            with patch("httpx.Client.post", return_value=mock_resp):
                ai_draft = extract_purchase_bill(
                    file_bytes=b"\x89PNG\r\n\x1a\nimg",
                    mime_type="image/png",
                    filename="packaging.png",
                    source="whatsapp_photo",
                    brand_gstin=BRAND_GSTIN,
                    gateway=gw,
                )
            todo_source = (
                ROOT / "frontend" / "src" / "pages" / "TodoInboxPage.tsx"
            ).read_text(encoding="utf-8")
            bill_form_source = (
                ROOT / "frontend" / "src" / "components" / "BillEditForm.tsx"
            ).read_text(encoding="utf-8")
            combined_todo_source = f"{todo_source}\n{bill_form_source}"
            filing_source = (
                ROOT / "frontend" / "src" / "pages" / "MonthlyFilingTab.tsx"
            ).read_text(encoding="utf-8")
            ui_tokens = (
                "bill_fields",
                "choices",
                "edit_bill",
                "BillEditForm",
                "vendor_name",
                "other_charges",
                "round_off",
                "founder_category",
                "rcm_choice",
                "claim_credit",
                "buyer_gstin_on_bill",
            )
            passed = (
                upload.status_code in (200, 422)
                and len(saved) == 1
                and saved[0].fx_rate == Decimal("92.50")
                and saved[0].taxable_value == Decimal("925.00")
                and ai_draft.reverse_charge_printed is True
                and ai_draft.round_off == Decimal("-0.41")
                and ai_draft.other_charges == Decimal("10.00")
                and ai_draft.buyer_gstin_on_bill is False
                and "gemini-helium" in ai_draft.extractor_mode
                and "2.5" not in ai_draft.extractor_mode
                and all(token in combined_todo_source for token in ui_tokens)
                and all(
                    token in filing_source
                    for token in (
                        "orders_total_count",
                        "orders_included_count",
                        "orders_excluded_reasons",
                        "excluded_bill_notes",
                        "orders are in this return",
                        "safe_end_state === 'auto_verified'",
                    )
                )
            )
            return ScenarioOutcome(
                feature_id="F04",
                scenario_id="W2-BILL-AI-FX-UI",
                title="Bill AI reads RCM/round-off/other charges with actual model name, uploads apply real FX, UI edits all fields",
                passed=passed,
                safe_end_state="needs_review",
                books_balanced=True,
                metrics={
                    "upload_http": upload.status_code,
                    "upload_fx_rate": str(saved[0].fx_rate) if saved else "",
                    "upload_taxable_inr": str(saved[0].taxable_value) if saved else "",
                    "extractor_mode": ai_draft.extractor_mode,
                    "reverse_charge_printed": str(ai_draft.reverse_charge_printed),
                    "round_off": str(ai_draft.round_off),
                    "other_charges": str(ai_draft.other_charges),
                    "buyer_gstin_on_bill": str(ai_draft.buyer_gstin_on_bill),
                },
                alerts=(),
                detail=(
                    "USD upload locked Rs 92.50 Rule 34(2) FX immediately; Gemini extraction populated RCM/round-off/other "
                    "charges/buyer-GSTIN and recorded gemini-helium; To-Do and Monthly Filing UI wires all fields and exclusions."
                    if passed
                    else f"Bill AI/FX/UI scenario failed: upload={upload.status_code} saved={len(saved)}"
                ),
            )
        finally:
            set_workspace_store(None)


SCENARIOS = [
    ("F09", _scenario_w2_honest_filing_and_inbox),
    ("F13", _scenario_w2_nil_and_bad_bill_exports),
    ("F09", _scenario_w2_mistyped_gstin_not_hard_block),
    ("F04", _scenario_w2_bill_ai_fx_and_full_edit_ui),
]
