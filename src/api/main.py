"""FastAPI entrypoint serving Lemon's plain-English UI cockpit and fail-closed APIs."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import queue
import re
import threading
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from urllib.parse import urlparse
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI, File, Form, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from src.api.security import (
    CSRF_HEADER_NAME,
    LocalSecurityMiddleware,
    get_csrf_token,
    inject_csrf_meta,
)

from src.ai.banking_feed import BankingFeedClient
from src.ai.bill_extractor import extract_and_screen_purchase_bill, extract_purchase_bill
from src.ai.browser_copilot import (
    BrowserCopilotRuntime,
    answer_portal_step_question,
    get_default_browser_runtime,
    get_runtime_capabilities,
    is_safe_action_target,
)
from src.ai.founder_chat import DEFAULT_SUGGESTIONS, answer_founder_question
from src.ai.fx_rates import lookup_usd_inr_rate
from src.ai.gateway import AIGateway
from src.ai.gmail_connector import ComposioGmailClient
from src.ai.gsp_client import GSPClient
from src.ai.shopify_graphql import ShopifyGraphQLClient
from src.db.migrations import normalize_return_period
from src.db.store import WorkspaceStore, resolve_default_db_path
from src.engine.bank_recon import reconcile_bank_statement
from src.engine.browser_playbooks import (
    advance_portal_session,
    build_portal_session_plan,
    list_portal_playbooks,
    validate_public_web_url,
)
from src.engine.compliance_schemes import (
    build_compliance_calendar,
    build_compliance_overview,
    evaluate_govt_schemes,
    evaluate_regulatory_alerts,
    extract_workspace_signals,
    load_sample_compliance_profile,
)
from src.engine.founder_inbox import build_founder_inbox
from src.engine.gst import (
    check_inverted_duty_trapped_itc,
    compute_apparel_gst,
    compute_d2c_gst,
    compute_rcm_igst,
    search_hsn_catalog,
    validate_gstin,
)
from src.engine.gsp_bridge import (
    load_sample_gsp_bundle,
    prepare_gsp_filing_bundle,
    recompute_ims_to_gstr2b,
    validate_gsp_submission,
)
from src.export.gstn_gstr1 import (
    dumps_gstn_gstr1_json,
    validate_gstn_gstr1_payload,
)
from src.export.gstn_gstr3b import (
    dumps_gstn_gstr3b_json,
    validate_gstn_gstr3b_payload,
)
from src.engine.gstp_pod import check_policy_1_2_1_isolation, evaluate_gstp_pod
from src.engine.gstr2b import reconcile_gstr2b
from src.engine.invoices import generate_rule46_invoice
from src.engine.launch_toolkit import (
    check_trademark_precheck,
    evaluate_reg01_preflight,
    evaluate_udyam_advisor,
    get_launch_catalogs,
    simulate_launch_pricing,
)
from src.engine.multichannel import (
    compute_isd_gstr6_distribution,
    generate_einvoice_irn_preflight,
    load_sample_multichannel_bundle,
    reconcile_multichannel_and_tcs,
)
from src.engine.purchase_bills import (
    reconcile_purchase_bill_batch,
    verify_and_book_purchase_bill,
)
from src.engine.reconcile_sales import STATE_CODE_TO_GST_PREFIX, reconcile_d2c_sales
from src.engine.roc_dataroom import (
    build_ca_cs_data_room_handoff,
    evaluate_dir3_kyc,
    evaluate_roc_compliance,
    load_sample_roc_bundle,
)
from src.engine.shopify_sync import (
    POLICY_1_2_1_NOTICE,
    audit_shopify_catalog,
    load_sample_shopify_catalog_json,
    validate_approved_diffs,
)
from src.engine.tds import (
    calculate_tds,
    check_meta_ads_and_tds,
    indian_fy_for_date,
    indian_quarter_for_date,
    normalize_indian_fy,
    normalize_tds_quarter,
)
from src.export.ca_audit_pack import (
    CAAuditPackError,
    build_complete_ca_audit_pack_zip,
)
from src.export.ca_pack import (
    export_gstr2b_recon_csv,
    export_gstr3b_ca_summary_json,
    export_tally_prime_xml,
    export_zoho_books_bills_csv,
)
from src.export.tds_register import build_tds_register_export
from src.ingest.bank_csv import (
    MAX_BANK_CSV_BYTES,
    load_sample_bank_bundle,
    parse_bank_statement_csv,
)
from src.ingest.gstr2b_json import (
    MAX_GSTR2B_BYTES,
    load_sample_gstr2b_json,
    parse_gstr2b_json,
)
from src.ingest.purchase_bills import (
    ALLOWED_UPLOAD_EXTS,
    ALLOWED_UPLOAD_MIMES,
    MAX_UPLOAD_BYTES,
    extract_text_from_pdf_bytes,
    infer_mime_type,
    inspect_pdf_bytes,
    load_sample_purchase_bill_texts,
)
from src.ingest.marketplace_csv import (
    build_amazon_multichannel_lines,
    build_flipkart_multichannel_lines,
    parse_amazon_mtr_csv,
    parse_amazon_settlement_csv,
    parse_flipkart_sales_csv,
    parse_flipkart_settlement_csv,
)
from src.ingest.razorpay_csv import parse_razorpay_settlement_csv
from src.ingest.shiprocket_csv import parse_shiprocket_csv
from src.ingest.shopify_csv import normalize_state_code, parse_shopify_orders
from src.schema import (
    BankRailType,
    BankReconRequest,
    BankReconResult,
    BrandProfile,
    BrandProfileUpdateRequest,
    BrowserActionRequest,
    BrowserActionResponse,
    BrowserHelperAskRequest,
    BrowserNavigateRequest,
    BrowserPageSnapshot,
    BrowserPortalType,
    BrowserSessionStartRequest,
    BrowserStepAdvanceRequest,
    BrowserStepKind,
    CAAuditPackRequest,
    CACSHandoffRequest,
    CAPackExportRequest,
    CAPackFormat,
    ChatAskRequest,
    ChatAskResponse,
    CompanyCreateRequest,
    CompanyGSTINCreateRequest,
    ComplianceProfileRequest,
    Dir3KycRequest,
    EInvoicePreFlightRequest,
    EntityType,
    default_return_period,
    default_today_ist,
    FounderAssistRequest,
    FounderAssistResponse,
    GSTCheckRequest,
    GmailConnectRequest,
    GmailDisconnectResponse,
    GmailSyncedItem,
    GmailSyncRequest,
    GmailSyncResponse,
    GSPAuthMode,
    GSPFilingPrepareRequest,
    GSPOutwardSupplyLine,
    GSPReturnType,
    GSPSubmitRequest,
    GSPSubmitResult,
    GSTPPodRequest,
    GSTR2BMatchStatus,
    GSTR2BReconRequest,
    IMSRecomputeRequest,
    InvertedDutyCheckRequest,
    ISDGstr6Request,
    LaunchPricingSimRequest,
    MarketplaceCSVImportRequest,
    MarketplaceCSVImportResponse,
    MAX_SAFE_MONEY,
    MultiChannelReconRequest,
    MultiSlabCheckRequest,
    OpeningCreditLedgerUpdateRequest,
    Policy121CheckRequest,
    PurchaseBillBatchRequest,
    PurchaseBillDraft,
    PurchaseBillExtractRequest,
    PurchaseBillSource,
    PurchaseBillVerifyRequest,
    RCMCheckRequest,
    ReconciliationException,
    Reg01PreFlightRequest,
    ROCComplianceRequest,
    Rule46InvoiceRequest,
    SafeEndState,
    SalesChannel,
    SalesReconRequest,
    SKUHsnOverrideUpsertRequest,
    ShopifyApplyDiffsRequest,
    ShopifyApplyDiffsResult,
    ShopifyAuditRequest,
    TDSCheckRequest,
    TDSRegisterCreateRequest,
    TrademarkPreCheckRequest,
    TriageBucket,
    UdyamAdvisorRequest,
    UnifiedFilingPrepareRequest,
    WorkspaceBillApproveRequest,
    WorkspaceBillSaveRequest,
)

ROOT = Path(__file__).resolve().parents[2]
STATIC_DIR = Path(__file__).resolve().parent / "static"
SAMPLE_DIR = ROOT / "datasets" / "sample_d2c_month"
FEATURE_LIST_PATH = ROOT / "feature_list.json"
HARNESS_REPORT_PATH = ROOT / "reports" / "latest_harness_report.md"
DEFAULT_DB_PATH = resolve_default_db_path()
_WORKSPACE_STORE_OVERRIDE: WorkspaceStore | None = None
_WORKSPACE_STORE_CACHE: WorkspaceStore | None = None
_WORKSPACE_STORE_CACHE_PATH: Path | None = None
_WORKSPACE_STORE_LOCK = threading.Lock()
_GMAIL_CLIENT_OVERRIDE: ComposioGmailClient | None = None
_BROWSER_RUNTIME_OVERRIDE: Any = None


@asynccontextmanager
async def lifespan(application: FastAPI) -> AsyncIterator[None]:
    """Initialize singleton WorkspaceStore once on startup and release on shutdown."""
    if _WORKSPACE_STORE_OVERRIDE is None:
        application.state.workspace_store = get_workspace_store()
    yield
    application.state.workspace_store = None
    clear_workspace_store_cache()


app = FastAPI(title="Lemon D2C OS", version="0.13.0", lifespan=lifespan)
app.add_middleware(LocalSecurityMiddleware)


def set_browser_runtime(runtime: Any) -> None:
    """Override the live Playwright runtime manager (used by isolated tests)."""
    global _BROWSER_RUNTIME_OVERRIDE
    _BROWSER_RUNTIME_OVERRIDE = runtime


def get_browser_runtime() -> BrowserCopilotRuntime | Any:
    """Return active BrowserCopilotRuntime manager."""
    if _BROWSER_RUNTIME_OVERRIDE is not None:
        return _BROWSER_RUNTIME_OVERRIDE
    return get_default_browser_runtime()


def set_gmail_client(client: ComposioGmailClient | None) -> None:
    """Override the Composio Gmail connector client (used by isolated tests)."""
    global _GMAIL_CLIENT_OVERRIDE
    _GMAIL_CLIENT_OVERRIDE = client


def get_gmail_client() -> ComposioGmailClient:
    """Return the active Composio Gmail client (re-reading .env cleanly unless overridden)."""
    if _GMAIL_CLIENT_OVERRIDE is not None:
        return _GMAIL_CLIENT_OVERRIDE
    return ComposioGmailClient()


def clear_workspace_store_cache() -> None:
    """Clear the cached singleton WorkspaceStore (used on shutdown or path/override changes)."""
    global _WORKSPACE_STORE_CACHE, _WORKSPACE_STORE_CACHE_PATH
    with _WORKSPACE_STORE_LOCK:
        _WORKSPACE_STORE_CACHE = None
        _WORKSPACE_STORE_CACHE_PATH = None


def set_workspace_store(store: WorkspaceStore | None) -> None:
    """Override the process SQLite store (used by isolated tests and evals)."""
    global _WORKSPACE_STORE_OVERRIDE
    _WORKSPACE_STORE_OVERRIDE = store
    if store is None:
        clear_workspace_store_cache()


def get_workspace_store() -> WorkspaceStore:
    """Return the active singleton WorkspaceStore without re-running migrations per request."""
    global _WORKSPACE_STORE_CACHE, _WORKSPACE_STORE_CACHE_PATH
    if _WORKSPACE_STORE_OVERRIDE is not None:
        return _WORKSPACE_STORE_OVERRIDE
    db_path = resolve_default_db_path()
    with _WORKSPACE_STORE_LOCK:
        if _WORKSPACE_STORE_CACHE is not None and _WORKSPACE_STORE_CACHE_PATH == db_path:
            return _WORKSPACE_STORE_CACHE
        store = WorkspaceStore(db_path)
        _WORKSPACE_STORE_CACHE = store
        _WORKSPACE_STORE_CACHE_PATH = db_path
        app.state.workspace_store = store
        return store

STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _safe_response(result_model: Any) -> JSONResponse:
    body = result_model.model_dump(mode="json")
    if result_model.safe_end_state == SafeEndState.AUTO_VERIFIED:
        return JSONResponse(status_code=200, content=body)
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": result_model.safe_end_state.value,
            "result": body,
        },
    )


@app.get("/", include_in_schema=False)
def serve_cockpit() -> HTMLResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        return HTMLResponse(content="<!doctype html><html><body><div id=\"root\"></div></body></html>", status_code=200)
    html_text = index_path.read_text(encoding="utf-8")
    return HTMLResponse(
        content=inject_csrf_meta(html_text),
        status_code=200,
        headers={
            "Cache-Control": "no-store",
            "X-Frame-Options": "DENY",
            "X-Content-Type-Options": "nosniff",
            "Referrer-Policy": "same-origin",
        },
    )


@app.get("/api/v1/security/csrf")
def security_csrf_token() -> JSONResponse:
    """Return the active per-session CSRF token for same-origin UI helpers."""
    return JSONResponse(
        status_code=200,
        content={
            "csrf_token": get_csrf_token(),
            "header_name": CSRF_HEADER_NAME,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "lemon-d2c-os"}


@app.get("/api/v1/status")
def system_status() -> dict[str, Any]:
    """Return live feature roadmap progress and latest automated safety check status."""
    features: list[dict[str, Any]] = []
    if FEATURE_LIST_PATH.exists():
        raw = json.loads(FEATURE_LIST_PATH.read_text(encoding="utf-8"))
        features = raw.get("features", [])

    harness_verdict = "NOT_RUN"
    harness_summary = "Run the automated quality gate to generate a report."
    if HARNESS_REPORT_PATH.exists():
        report_text = HARNESS_REPORT_PATH.read_text(encoding="utf-8")
        for line in report_text.splitlines():
            if line.startswith("- **Overall Judge Verdict:**"):
                harness_verdict = line.split("`")[1] if "`" in line else "PASS"
            elif line.startswith("- **Summary:**"):
                harness_summary = line.replace("- **Summary:**", "").strip()

    completed = sum(1 for f in features if f.get("passes") is True)
    return {
        "service": "lemon-d2c-os",
        "completed_features": completed,
        "total_features": len(features),
        "harness_verdict": harness_verdict,
        "harness_summary": harness_summary,
        "features": features,
    }


@app.get("/api/v1/demo/sample-month")
def demo_sample_month() -> dict[str, str]:
    """Return built-in sample D2C month CSVs (with alerts and resolved variant) for 1-click UI testing."""
    shopify_csv = (SAMPLE_DIR / "shopify_orders.csv").read_text(encoding="utf-8")
    shiprocket_csv = (SAMPLE_DIR / "shiprocket_shipments.csv").read_text(encoding="utf-8")
    razorpay_csv = (SAMPLE_DIR / "razorpay_settlements.csv").read_text(encoding="utf-8")
    resolved_shiprocket_csv = shiprocket_csv.replace(
        "#1005,AWB90005,Delhivery,Delivered,COD,1499.00,1499.00,0.00,,,70.00,0.00,118.00,2026-12-06,",
        "#1005,AWB90005,Delhivery,Delivered,COD,1499.00,1499.00,1499.00,SRUTR2026121405,2026-12-14,70.00,0.00,0.00,2026-12-06,",
    )
    return {
        "seller_state": "MH",
        "recon_date": "2026-12-14",
        "shopify_csv": shopify_csv,
        "shiprocket_csv": shiprocket_csv,
        "resolved_shiprocket_csv": resolved_shiprocket_csv,
        "razorpay_csv": razorpay_csv,
    }


@app.post("/api/v1/audit/gst2-check")
def audit_gst2_check(payload: GSTCheckRequest) -> JSONResponse:
    result = compute_apparel_gst(
        mrp=payload.mrp,
        discount=payload.discount,
        seller_state=payload.seller_state,
        buyer_state=payload.buyer_state,
        supply_date=payload.supply_date,
    )
    return _safe_response(result)


@app.post("/api/v1/audit/rcm-check")
def audit_rcm_check(payload: RCMCheckRequest) -> JSONResponse:
    """Calculate 18% IGST under Reverse Charge on foreign SaaS bills (Shopify, OpenAI, etc.)."""
    try:
        igst = compute_rcm_igst(payload.usd_amount, payload.fx_rate)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    inr_value = (payload.usd_amount * payload.fx_rate).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return JSONResponse(
        status_code=200,
        content={
            "safe_end_state": SafeEndState.AUTO_VERIFIED.value,
            "usd_amount": str(payload.usd_amount),
            "fx_rate": str(payload.fx_rate),
            "inr_value": str(inr_value),
            "rcm_igst_18": str(igst),
            "plain_english": (
                f"On a ${payload.usd_amount} foreign software bill (Rs {inr_value} at "
                f"Rs {payload.fx_rate}/USD), pay Rs {igst} IGST under Reverse Charge in "
                "GSTR-3B Table 3.1(d) — then claim the exact same Rs "
                f"{igst} back as Input Tax Credit in Table 4(A)(3)."
            ),
        },
    )


@app.post("/api/v1/reconcile/sales")
def reconcile_sales_endpoint(payload: SalesReconRequest) -> JSONResponse:
    """Reconcile Shopify Orders, Shiprocket COD/RTO, and Razorpay Settlement CSVs."""
    orders = parse_shopify_orders(payload.shopify_csv, default_date=payload.recon_date)
    shipments = parse_shiprocket_csv(payload.shiprocket_csv, default_date=payload.recon_date)
    settlements = parse_razorpay_settlement_csv(
        payload.razorpay_csv,
        default_date=payload.recon_date,
    )
    summary = reconcile_d2c_sales(
        orders=orders,
        shipments=shipments,
        settlements=settlements,
        seller_state=payload.seller_state,
        recon_date=payload.recon_date,
    )
    return _safe_response(summary)


# --- F03 Endpoints: HSN Catalog, GSTIN Mod-36, Multi-Slab/Combo/Table 12, Inverted Duty, TDS 194C, Rule 46 Invoices ---


@app.get("/api/v1/hsn/catalog")
def hsn_catalog_endpoint(q: str = "", supply_date: date | None = None) -> dict[str, Any]:
    entries = search_hsn_catalog(q, supply_date=supply_date)
    return {
        "count": len(entries),
        "notification": "Notification No. 09/2025-CT(R) (GST 2.0 effective Sept 22, 2025)",
        "supply_date": supply_date.isoformat() if supply_date else None,
        "entries": [e.model_dump(mode="json") for e in entries],
    }


@app.get("/api/v1/hsn/overrides")
def list_hsn_overrides_endpoint(
    company_id: str | None = None,
    q: str = "",
) -> JSONResponse:
    try:
        items = get_workspace_store().list_sku_hsn_overrides(company_id=company_id, query=q)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    return JSONResponse(
        status_code=200,
        content={
            "count": len(items),
            "overrides": [item.model_dump(mode="json") for item in items],
        },
    )


@app.post("/api/v1/hsn/overrides")
def upsert_hsn_override_endpoint(payload: SKUHsnOverrideUpsertRequest) -> JSONResponse:
    try:
        rec = get_workspace_store().upsert_sku_hsn_override(payload)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    return JSONResponse(
        status_code=200,
        content={"status": "saved", "override": rec.model_dump(mode="json")},
    )


@app.delete("/api/v1/hsn/overrides/{sku}")
def delete_hsn_override_endpoint(
    sku: str,
    company_id: str | None = None,
) -> JSONResponse:
    try:
        deleted = get_workspace_store().delete_sku_hsn_override(sku, company_id=company_id)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    if not deleted:
        return JSONResponse(
            status_code=404,
            content={
                "status": "not_found",
                "sku": sku,
                "error": f"SKU override '{sku}' was not found.",
            },
        )
    return JSONResponse(status_code=200, content={"status": "deleted", "sku": sku})


@app.get("/api/v1/gst/validate-gstin/{gstin}")
def validate_gstin_endpoint(gstin: str) -> JSONResponse:
    res = validate_gstin(gstin)
    return JSONResponse(status_code=200 if res.valid else 422, content=res.model_dump(mode="json"))


@app.post("/api/v1/gst/check-multi")
def check_multi_slab_endpoint(payload: MultiSlabCheckRequest) -> JSONResponse:
    sku_overrides = None
    if any(item.sku.strip() for item in payload.items):
        sku_overrides = get_workspace_store().get_sku_hsn_override_map()
    return _safe_response(compute_d2c_gst(payload, sku_hsn_overrides=sku_overrides))


@app.post("/api/v1/gst/inverted-duty")
def check_inverted_duty_endpoint(payload: InvertedDutyCheckRequest) -> JSONResponse:
    return _safe_response(check_inverted_duty_trapped_itc(payload))


@app.post("/api/v1/tds/meta-check")
def check_tds_meta_endpoint(payload: TDSCheckRequest) -> JSONResponse:
    return _safe_response(check_meta_ads_and_tds(payload))


@app.post("/api/v1/tds/calculate")
def calculate_tds_endpoint(payload: TDSCheckRequest) -> JSONResponse:
    return _safe_response(calculate_tds(payload))


def _tds_validation_error(exc: ValueError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
            "error": str(exc),
        },
    )


@app.post("/api/v1/tds/register/entries")
def record_tds_entry_endpoint(payload: TDSRegisterCreateRequest) -> JSONResponse:
    try:
        record, result = get_workspace_store().record_tds_entry(payload)
    except ValueError as exc:
        return _tds_validation_error(exc)
    entry_body = record.model_dump(mode="json")
    calc_body = result.model_dump(mode="json")
    if result.safe_end_state == SafeEndState.AUTO_VERIFIED:
        return JSONResponse(
            status_code=200,
            content={
                "status": "saved",
                "safe_end_state": result.safe_end_state.value,
                "entry": entry_body,
                "calculation": calc_body,
                "result": calc_body,
            },
        )
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": result.safe_end_state.value,
            "entry": entry_body,
            "calculation": calc_body,
            "result": calc_body,
        },
    )


@app.get("/api/v1/tds/register/entries")
def list_tds_entries_endpoint(
    company_id: str | None = None,
    financial_year: str = "",
    quarter: str = "",
    section_code: str = "",
    return_period: str = "",
) -> JSONResponse:
    try:
        entries = get_workspace_store().list_tds_entries(
            company_id=company_id,
            financial_year=financial_year,
            quarter=quarter,
            section_code=section_code,
            return_period=return_period,
        )
    except ValueError as exc:
        return _tds_validation_error(exc)
    return JSONResponse(
        status_code=200,
        content={
            "count": len(entries),
            "entries": [e.model_dump(mode="json") for e in entries],
        },
    )


@app.get("/api/v1/tds/register/vendor-totals")
def list_tds_vendor_totals_endpoint(
    company_id: str | None = None,
    financial_year: str = "",
) -> JSONResponse:
    try:
        totals = get_workspace_store().list_tds_vendor_fy_totals(
            company_id=company_id,
            financial_year=financial_year,
        )
    except ValueError as exc:
        return _tds_validation_error(exc)
    return JSONResponse(
        status_code=200,
        content={
            "count": len(totals),
            "vendor_totals": [t.model_dump(mode="json") for t in totals],
        },
    )


@app.delete("/api/v1/tds/register/entries/{entry_id}")
def delete_tds_entry_endpoint(
    entry_id: str,
    company_id: str | None = None,
) -> JSONResponse:
    try:
        deleted = get_workspace_store().delete_tds_entry(
            entry_id, company_id=company_id
        )
    except ValueError as exc:
        return _tds_validation_error(exc)
    if not deleted:
        return JSONResponse(
            status_code=404,
            content={
                "status": "not_found",
                "entry_id": entry_id,
                "error": f"TDS register entry '{entry_id}' was not found.",
            },
        )
    return JSONResponse(
        status_code=200,
        content={"status": "deleted", "entry_id": entry_id},
    )


@app.get("/api/v1/tds/export/challan-281")
def export_tds_challan_281_endpoint(
    company_id: str | None = None,
    financial_year: str = "",
    return_period: str = "",
    quarter: str = "",
    format: str = "csv",
) -> Response:
    store = get_workspace_store()
    try:
        fy = normalize_indian_fy(financial_year)
        q_label = normalize_tds_quarter(quarter)
        cid = (
            company_id.strip()
            if company_id and company_id.strip()
            else store.get_active_company_id()
        )
        entries = store.list_tds_entries(
            company_id=company_id,
            financial_year=fy,
            quarter=q_label,
            return_period=return_period,
        )
        totals = store.list_tds_vendor_fy_totals(
            company_id=company_id,
            financial_year=fy,
        )
    except ValueError as exc:
        return _tds_validation_error(exc)
    result = build_tds_register_export(
        cid, fy, entries, totals, quarter=q_label
    )
    fy_slug = fy or "all"
    if format == "csv":
        return Response(
            content=result.challan_281_csv,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="challan_281_{fy_slug}.csv"'
                )
            },
        )
    if format == "json":
        body = result.model_dump(mode="json")
        body["totals"] = {
            "total_taxable_inr": str(result.total_taxable_inr),
            "total_regular_tds_inr": str(result.total_regular_tds_inr),
            "total_catchup_tds_inr": str(result.total_catchup_tds_inr),
            "total_tds_payable_inr": str(result.total_tds_payable_inr),
            "total_sec_195_remittance_inr": str(result.total_sec_195_remittance_inr),
        }
        return JSONResponse(status_code=200, content=body)
    return _tds_validation_error(
        ValueError("Unsupported challan-281 format; use 'csv' or 'json'.")
    )


@app.get("/api/v1/tds/export/form-26q")
def export_tds_form_26q_endpoint(
    company_id: str | None = None,
    financial_year: str = "",
    quarter: str = "",
    format: str = "csv",
) -> Response:
    store = get_workspace_store()
    try:
        fy = normalize_indian_fy(financial_year)
        q_label = normalize_tds_quarter(quarter)
        cid = (
            company_id.strip()
            if company_id and company_id.strip()
            else store.get_active_company_id()
        )
        entries = store.list_tds_entries(
            company_id=company_id,
            financial_year=fy,
            quarter=q_label,
        )
        totals = store.list_tds_vendor_fy_totals(
            company_id=company_id,
            financial_year=fy,
        )
    except ValueError as exc:
        return _tds_validation_error(exc)
    result = build_tds_register_export(
        cid, fy, entries, totals, quarter=q_label
    )
    fy_slug = fy or "all"
    q_slug = q_label or "all"
    if format == "csv":
        return Response(
            content=result.form_26q_csv,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="form_26q_{fy_slug}_{q_slug}.csv"'
                )
            },
        )
    if format == "json":
        return JSONResponse(
            status_code=200, content=result.model_dump(mode="json")
        )
    if format == "27q_csv":
        return Response(
            content=result.form_27q_review_csv,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="form_27q_sec195_{fy_slug}_{q_slug}.csv"'
                )
            },
        )
    return _tds_validation_error(
        ValueError("Unsupported form-26q format; use 'csv', 'json', or '27q_csv'.")
    )


@app.post("/api/v1/invoices/generate")
def generate_invoice_endpoint(payload: Rule46InvoiceRequest) -> JSONResponse:
    return _safe_response(generate_rule46_invoice(payload))


# --- F04 Endpoints: Scattered Purchase Bill Vault, Digital PDF / Multimodal Extractor & Approval Queue ---


def _bill_upload_error(message: str) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
            "error": message,
        },
    )


@app.get("/api/v1/bills/samples")
def purchase_bill_samples_endpoint() -> dict[str, Any]:
    """Return 6 realistic scattered D2C purchase bill drafts and their verified batch state."""
    brand_state = "MH"
    brand_gstin = "27AABCL1234C1Z4"
    gateway = AIGateway(offline_mode=True)
    drafts = [
        extract_purchase_bill(
            raw_text=item["raw_text"],
            filename=item["filename"],
            source=PurchaseBillSource(item["source"]),
            bill_id=item["bill_id"],
            brand_gstin=brand_gstin,
            gateway=gateway,
        )
        for item in load_sample_purchase_bill_texts()
    ]
    batch = reconcile_purchase_bill_batch(
        drafts,
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=date(2026, 12, 14),
    )
    return {
        "brand_state": brand_state,
        "brand_gstin": brand_gstin,
        "drafts": [d.model_dump(mode="json") for d in drafts],
        "batch": batch.model_dump(mode="json"),
    }


@app.post("/api/v1/bills/extract")
def extract_purchase_bill_endpoint(payload: PurchaseBillExtractRequest) -> JSONResponse:
    """Extract bill fields from pasted text, PDF base64, or photo base64 and verify deterministically."""
    file_bytes: bytes | None = None
    raw_text = payload.raw_text
    source = payload.source
    mime_type = infer_mime_type(payload.filename, payload.mime_type)

    if payload.file_base64.strip():
        if len(payload.file_base64) > 14_500_000:
            return _bill_upload_error("Encoded file exceeds 10 MB maximum upload limit.")
        try:
            file_bytes = base64.b64decode(payload.file_base64.strip(), validate=True)
        except (ValueError, binascii.Error):
            return _bill_upload_error("Invalid base64 attachment payload.")
        if len(file_bytes) > MAX_UPLOAD_BYTES:
            return _bill_upload_error("Attachment exceeds 10 MB maximum upload limit.")
        if mime_type not in ALLOWED_UPLOAD_MIMES:
            return _bill_upload_error(
                f"Unsupported file type '{mime_type or payload.filename}'. Upload PDF, PNG, JPG, WEBP, or TXT."
            )
        if mime_type == "application/pdf":
            if source == PurchaseBillSource.TEXT_PASTE:
                source = PurchaseBillSource.PDF_DIGITAL
            pdf_text, _ = extract_text_from_pdf_bytes(file_bytes)
            if pdf_text:
                raw_text = pdf_text
        elif mime_type == "text/plain":
            if not raw_text.strip():
                raw_text = file_bytes.decode("utf-8", errors="replace")
            file_bytes = None
        elif source == PurchaseBillSource.TEXT_PASTE:
            source = PurchaseBillSource.WHATSAPP_PHOTO

    draft = extract_purchase_bill(
        raw_text=raw_text,
        file_bytes=file_bytes,
        mime_type=mime_type,
        filename=payload.filename,
        source=source,
        brand_gstin=payload.brand_gstin,
    )
    result = verify_and_book_purchase_bill(
        draft,
        brand_state=payload.brand_state,
        brand_gstin=payload.brand_gstin,
        booking_date=payload.booking_date,
    )
    return _safe_response(result)


@app.post("/api/v1/bills/upload")
async def upload_purchase_bill_endpoint(
    file: Annotated[UploadFile, File()],
    brand_state: Annotated[str, Form()] = "",
    brand_gstin: Annotated[str, Form()] = "",
    save_to_workspace: Annotated[bool, Form()] = False,
) -> JSONResponse:
    """Upload a PDF, image (JPG/PNG/WEBP), or TXT purchase bill, screen for relevance, and verify deterministically."""
    filename = (file.filename or "uploaded_bill").strip()
    ext = Path(filename).suffix.lower()
    mime_type = infer_mime_type(filename, file.content_type or "")

    if ext and ext not in ALLOWED_UPLOAD_EXTS:
        return _bill_upload_error(
            f"Unsupported file extension '{ext}'. Upload a PDF, JPG, PNG, WEBP, or TXT bill."
        )
    if mime_type not in ALLOWED_UPLOAD_MIMES:
        return _bill_upload_error(
            f"Unsupported MIME type '{mime_type}'. Upload a PDF, JPG, PNG, WEBP, or TXT bill."
        )

    raw_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
    if not raw_bytes:
        return _bill_upload_error("Uploaded file is empty.")
    if len(raw_bytes) > MAX_UPLOAD_BYTES:
        return _bill_upload_error("Uploaded file exceeds 10 MB maximum size.")

    raw_text = ""
    file_bytes: bytes | None = raw_bytes
    source = PurchaseBillSource.WHATSAPP_PHOTO
    is_encrypted = False

    if mime_type == "text/plain":
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        file_bytes = None
        source = PurchaseBillSource.TEXT_PASTE
    elif mime_type == "application/pdf":
        source = PurchaseBillSource.PDF_DIGITAL
        raw_text, _, is_encrypted = inspect_pdf_bytes(raw_bytes)
        if is_encrypted:
            return _bill_upload_error(
                "This PDF is password-protected (common for bank or credit card statements). "
                "Unlock it first or upload an unprotected GST invoice PDF."
            )

    store = get_workspace_store() if save_to_workspace else None
    profile = store.get_brand_profile() if store is not None else None
    resolved_brand_gstin = brand_gstin.strip() or (profile.brand_gstin if profile else "")
    resolved_brand_state = brand_state.strip() or (profile.brand_state if profile else "MH") or "MH"
    resolved_brand_name = profile.brand_name if profile else ""

    doc_sha = hashlib.sha256(raw_bytes).hexdigest()
    target_bill_id = f"UP-{doc_sha[:8].upper()}" if save_to_workspace else ""

    draft, decision = extract_and_screen_purchase_bill(
        raw_text=raw_text,
        file_bytes=file_bytes,
        mime_type=mime_type,
        filename=filename,
        source=source,
        bill_id=target_bill_id,
        brand_name=resolved_brand_name,
        brand_gstin=resolved_brand_gstin,
        is_encrypted=is_encrypted,
    )
    if not decision.is_relevant_gst_invoice or draft.extractor_mode == "screened_out":
        return _bill_upload_error(
            decision.skip_reason or "This document is not a valid GST purchase invoice for your company."
        )

    if save_to_workspace and store is not None:
        result, _ = store.save_purchase_bill(draft, booking_date=date.today(), actor="founder")
        store.save_bill_document(
            draft.bill_id,
            filename=filename,
            mime_type=mime_type,
            file_bytes=raw_bytes,
        )
    else:
        result = verify_and_book_purchase_bill(
            draft,
            brand_state=resolved_brand_state,
            brand_gstin=resolved_brand_gstin,
        )
    return _safe_response(result)


@app.post("/api/v1/bills/verify")
def verify_purchase_bill_endpoint(payload: PurchaseBillVerifyRequest) -> JSONResponse:
    result = verify_and_book_purchase_bill(
        payload.draft,
        brand_state=payload.brand_state,
        brand_gstin=payload.brand_gstin,
        booking_date=payload.booking_date,
    )
    return _safe_response(result)


@app.post("/api/v1/bills/batch")
def verify_purchase_bill_batch_endpoint(payload: PurchaseBillBatchRequest) -> JSONResponse:
    batch = reconcile_purchase_bill_batch(
        payload.bills,
        brand_state=payload.brand_state,
        brand_gstin=payload.brand_gstin,
        booking_date=payload.booking_date,
    )
    return _safe_response(batch)


# --- F04 Extension: Composio 1-Click Gmail Invoice Connector ---


@app.get("/api/v1/gmail/status")
def gmail_status_endpoint() -> dict[str, Any]:
    """Return whether Composio is configured, Gmail is connected, and how many emails are synced."""
    store = get_workspace_store()
    synced_count, last_sync_at = store.get_gmail_sync_stats()
    status = get_gmail_client().get_connection_status(
        synced_emails_count=synced_count,
        last_sync_at=last_sync_at,
    )
    return status.model_dump(mode="json")


@app.post("/api/v1/gmail/connect")
def gmail_connect_endpoint(payload: GmailConnectRequest) -> JSONResponse:
    """Generate a 1-click Google OAuth consent redirect link via Composio."""
    resp = get_gmail_client().create_connect_link(
        user_id=payload.user_id.strip() or None,
        callback_url=payload.callback_url.strip() or "http://127.0.0.1:8000/?gmail_connected=1",
        alias=payload.alias.strip(),
    )
    return _safe_response(resp)


@app.delete("/api/v1/gmail/accounts/{connected_account_id}")
def gmail_disconnect_endpoint(connected_account_id: str) -> JSONResponse:
    """Disconnect a specific Gmail inbox from Composio cleanly."""
    try:
        resp = get_gmail_client().disconnect_account(connected_account_id)
    except ValueError as exc:
        return _safe_response(
            GmailDisconnectResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                connected_account_id=connected_account_id,
                disconnected=False,
                plain_english_message=str(exc),
            )
        )
    if resp.disconnected:
        get_workspace_store().record_audit_event(
            entity_type="gmail_account",
            entity_id=resp.connected_account_id,
            action="account_disconnected",
            actor="founder",
            detail=f"Disconnected Gmail account {resp.connected_account_id}.",
        )
    return _safe_response(resp)


def _run_gmail_sync(
    payload: GmailSyncRequest,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> GmailSyncResponse:
    """Fetch invoice attachments across one or multiple Gmail inboxes, screen, extract, dedup & verify."""
    def _emit_step(step_id: str, status: str, title: str, detail: str = "") -> None:
        if on_progress is not None:
            on_progress(
                {
                    "type": "step",
                    "id": step_id,
                    "status": status,
                    "title": title,
                    "detail": detail,
                }
            )

    store = get_workspace_store()
    profile = store.get_brand_profile()
    brand_state = payload.brand_state.strip() or profile.brand_state
    brand_gstin = payload.brand_gstin.strip() or profile.brand_gstin
    booking_dt = date(2026, 12, 14) if payload.demo_mode else default_today_ist()
    client = get_gmail_client()

    try:
        (
            mode,
            query_used,
            accounts_synced,
            emails_scanned,
            attachments,
            skipped_unsupported,
        ) = client.fetch_invoice_attachments(
            days_back=payload.days_back,
            max_emails=payload.max_emails,
            custom_query=payload.custom_query,
            connected_account_ids=payload.connected_account_ids,
            demo_mode=payload.demo_mode,
            on_progress=on_progress,
        )
    except ValueError as exc:
        err_code = str(exc)
        if err_code == "COMPOSIO_API_KEY_MISSING":
            note = (
                "Add a free COMPOSIO_API_KEY in .env first, or click 'Preview Multi-Gmail Sync' "
                "to test how Lemon fetches and checks Gmail invoices."
            )
        elif err_code == "GMAIL_NOT_CONNECTED":
            note = (
                "Click 'Connect Gmail (1-Click)' once and sign in with Google before fetching your live inbox."
            )
        elif err_code == "GMAIL_ACCOUNT_NOT_FOUND":
            note = "The selected Gmail inbox is no longer active. Click Refresh Status to update your connected list."
        else:
            note = f"Could not fetch Gmail invoices safely: {err_code}"
        _emit_step("gmail_not_ready", "warning", "Gmail not ready", note)
        return GmailSyncResponse(
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            mode="not_ready",
            query_used=client.build_invoice_query(
                days_back=payload.days_back, custom_query=payload.custom_query
            ),
            accounts_synced=0,
            emails_scanned=0,
            imported_count=0,
            duplicate_skipped_count=0,
            cross_inbox_duplicate_count=0,
            unsupported_skipped_count=0,
            filtered_out_count=0,
            needs_review_count=0,
            auto_verified_count=0,
            hard_blocked_count=0,
            saved_to_workspace=False,
            plain_english_summary=note,
        )
    except Exception as exc:
        _emit_step("gmail_sync_err", "warning", "Gmail sync paused", type(exc).__name__)
        return GmailSyncResponse(
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            mode="sync_error",
            query_used=client.build_invoice_query(
                days_back=payload.days_back, custom_query=payload.custom_query
            ),
            accounts_synced=0,
            emails_scanned=0,
            imported_count=0,
            duplicate_skipped_count=0,
            cross_inbox_duplicate_count=0,
            unsupported_skipped_count=0,
            filtered_out_count=0,
            needs_review_count=0,
            auto_verified_count=0,
            hard_blocked_count=0,
            saved_to_workspace=False,
            plain_english_summary=(
                f"Gmail sync paused safely ({type(exc).__name__}). Try again or inspect with Preview Sync."
            ),
        )

    items: list[GmailSyncedItem] = []
    imported_drafts: list[PurchaseBillDraft] = []
    seen_invoice_keys: dict[tuple[str, str], str] = {}
    duplicate_skipped = 0
    cross_inbox_duplicates = 0
    unsupported_skipped = len(skipped_unsupported)
    filtered_out_count = 0
    auto_verified_count = 0
    needs_review_count = 0
    hard_blocked_count = 0
    gw = AIGateway(offline_mode=True) if payload.demo_mode else AIGateway()

    for msg_id, att_id, sender, subject, filename, acct_label in skipped_unsupported:
        items.append(
            GmailSyncedItem(
                gmail_message_id=msg_id,
                gmail_attachment_id=att_id,
                account_label=acct_label,
                sender=sender,
                subject=subject,
                filename=filename,
                status="skipped_unsupported",
                safe_end_state=SafeEndState.NEEDS_REVIEW,
                plain_english_note=f"Skipped '{filename}' because it is not a supported PDF/photo/text invoice.",
            )
        )

    msgs_with_invoice_pdf = {
        a.gmail_message_id
        for a in attachments
        if a.filename.lower().startswith("invoice") and a.filename.lower().endswith(".pdf")
    }

    for att in attachments:
        if (
            not payload.demo_mode
            and att.gmail_message_id in msgs_with_invoice_pdf
            and att.filename.lower().startswith("receipt")
        ):
            duplicate_skipped += 1
            _emit_step(
                f"att_{att.gmail_message_id}_{att.filename}",
                "skipped",
                f"Duplicate companion receipt skipped: {att.filename}",
                "Invoice PDF from the same email is already included",
            )
            items.append(
                GmailSyncedItem(
                    gmail_message_id=att.gmail_message_id,
                    gmail_attachment_id=att.gmail_attachment_id,
                    account_label=att.account_label,
                    sender=att.sender,
                    subject=att.subject,
                    received_at=att.received_at,
                    filename=att.filename,
                    bill_id="",
                    status="skipped_duplicate",
                    safe_end_state=SafeEndState.AUTO_VERIFIED,
                    plain_english_note=(
                        f"Skipped companion payment receipt '{att.filename}' because the "
                        "invoice PDF from the same email is already included."
                    ),
                )
            )
            continue

        content_sha256 = hashlib.sha256(att.file_bytes).hexdigest()
        if payload.save_to_workspace:
            existing_bill_id = (
                store.is_gmail_attachment_synced(
                    att.gmail_message_id, att.gmail_attachment_id, account_id=att.account_id
                )
                or store.is_gmail_message_filename_synced(
                    att.gmail_message_id, att.filename, account_id=att.account_id
                )
            )
            if existing_bill_id:
                duplicate_skipped += 1
                _emit_step(
                    f"att_{att.gmail_message_id}_{att.filename}",
                    "skipped",
                    f"Duplicate skipped: {att.filename}",
                    f"Already saved as {existing_bill_id}",
                )
                items.append(
                    GmailSyncedItem(
                        gmail_message_id=att.gmail_message_id,
                        gmail_attachment_id=att.gmail_attachment_id,
                        account_label=att.account_label,
                        sender=att.sender,
                        subject=att.subject,
                        received_at=att.received_at,
                        filename=att.filename,
                        bill_id=existing_bill_id,
                        status="skipped_duplicate",
                        safe_end_state=SafeEndState.AUTO_VERIFIED,
                        plain_english_note=(
                            f"Already imported earlier as {existing_bill_id} — skipped safely to prevent double GST credit."
                        ),
                    )
                )
                continue

        raw_text = ""
        file_bytes: bytes | None = att.file_bytes
        is_encrypted = False
        if att.mime_type == "text/plain":
            raw_text = att.file_bytes.decode("utf-8", errors="replace")
            file_bytes = None
        elif att.mime_type == "application/pdf":
            extracted_txt, _, is_encrypted = inspect_pdf_bytes(att.file_bytes)
            if extracted_txt:
                raw_text = extracted_txt

        if payload.demo_mode:
            short_hash = hashlib.sha256(
                f"{att.account_id}:{att.gmail_message_id}:{att.gmail_attachment_id}".encode("utf-8")
            ).hexdigest()[:8].upper()
        else:
            short_hash = hashlib.sha256(
                f"{att.account_id}:{att.gmail_message_id}:{att.filename.lower()}:{content_sha256[:16]}".encode("utf-8")
            ).hexdigest()[:8].upper()
        bill_id = f"GMAIL-{short_hash}"

        if not payload.demo_mode:
            _emit_step(
                f"att_{bill_id}",
                "running",
                f"Checking {att.filename}",
                f"Verifying whether this is a GST bill for {profile.brand_name}",
            )
            draft, decision = extract_and_screen_purchase_bill(
                raw_text=raw_text,
                file_bytes=file_bytes,
                mime_type=att.mime_type,
                filename=att.filename,
                source=PurchaseBillSource.GMAIL_SYNC,
                bill_id=bill_id,
                brand_name=profile.brand_name,
                brand_gstin=brand_gstin,
                subject=att.subject,
                sender=att.sender,
                is_encrypted=is_encrypted,
                gateway=gw,
            )
            if (
                not decision.is_relevant_gst_invoice
                or draft.extractor_mode in {"screened_out", "gemini_error_fallback"}
            ):
                reason = (
                    decision.skip_reason
                    or "Skipped — not a readable GST purchase invoice for your company."
                )
                filtered_out_count += 1
                _emit_step(
                    f"att_{bill_id}",
                    "skipped",
                    f"Filtered out {att.filename}",
                    reason,
                )
                items.append(
                    GmailSyncedItem(
                        gmail_message_id=att.gmail_message_id,
                        gmail_attachment_id=att.gmail_attachment_id,
                        account_label=att.account_label,
                        sender=att.sender,
                        subject=att.subject,
                        received_at=att.received_at,
                        filename=att.filename,
                        bill_id="",
                        status="skipped_filtered",
                        safe_end_state=SafeEndState.AUTO_VERIFIED,
                        plain_english_note=reason,
                    )
                )
                continue
        else:
            draft = extract_purchase_bill(
                raw_text=raw_text,
                file_bytes=file_bytes,
                mime_type=att.mime_type,
                filename=att.filename,
                source=PurchaseBillSource.GMAIL_SYNC,
                bill_id=bill_id,
                brand_gstin=brand_gstin,
                gateway=gw,
            )

        if (
            not payload.demo_mode
            and draft.currency.strip().upper() == "USD"
            and draft.usd_amount > Decimal("0.00")
            and not draft.fx_rate_source
        ):
            quote = lookup_usd_inr_rate(draft.invoice_date)
            if quote.is_live_reference:
                inr_val = (draft.usd_amount * quote.rate).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                draft = draft.model_copy(
                    update={
                        "fx_rate": quote.rate,
                        "fx_rate_source": quote.source_label,
                        "fx_rate_date": quote.effective_date,
                        "taxable_value": inr_val,
                        "total_amount": inr_val,
                    }
                )
                _emit_step(
                    f"fx_{bill_id}",
                    "done",
                    f"Applied Rule 34(2) rate for {att.filename}",
                    f"₹{quote.rate}/USD ({quote.effective_date.isoformat()}, {quote.source_label})",
                )

        # Cross-inbox duplicate protection: vendor GSTIN (or vendor name) + invoice number
        inv_norm = draft.invoice_no.strip().upper()
        vendor_key = draft.vendor_gstin.strip().upper() or draft.vendor_name.strip().lower()
        inv_key = (vendor_key, inv_norm) if inv_norm else None
        existing_inv_bill = seen_invoice_keys.get(inv_key) if inv_key else None
        if existing_inv_bill is None and payload.save_to_workspace and inv_norm:
            existing_inv_bill = store.find_existing_bill_by_vendor_invoice(
                vendor_gstin=draft.vendor_gstin,
                invoice_no=draft.invoice_no,
                vendor_name=draft.vendor_name,
            )
        if existing_inv_bill is None and payload.save_to_workspace and not payload.demo_mode:
            existing_inv_bill = store.find_existing_bill_by_sha256(content_sha256)

        if existing_inv_bill:
            duplicate_skipped += 1
            cross_inbox_duplicates += 1
            if not payload.demo_mode:
                _emit_step(
                    f"att_{bill_id}",
                    "skipped",
                    f"Duplicate invoice skipped: {att.filename}",
                    f"Matches earlier bill {existing_inv_bill} ({draft.invoice_no})",
                )
            if payload.save_to_workspace:
                store.record_gmail_synced_attachment(
                    gmail_message_id=att.gmail_message_id,
                    gmail_attachment_id=att.gmail_attachment_id,
                    sender=att.sender,
                    subject=att.subject,
                    filename=att.filename,
                    bill_id=existing_inv_bill,
                    account_id=att.account_id,
                    actor="gmail_connector",
                )
            items.append(
                GmailSyncedItem(
                    gmail_message_id=att.gmail_message_id,
                    gmail_attachment_id=att.gmail_attachment_id,
                    account_label=att.account_label,
                    sender=att.sender,
                    subject=att.subject,
                    received_at=att.received_at,
                    filename=att.filename,
                    bill_id=existing_inv_bill,
                    status="skipped_duplicate",
                    safe_end_state=SafeEndState.AUTO_VERIFIED,
                    vendor_name=draft.vendor_name,
                    invoice_no=draft.invoice_no,
                    total_amount=draft.total_amount,
                    plain_english_note=(
                        f"Cross-inbox duplicate: invoice {draft.invoice_no} was already imported as "
                        f"{existing_inv_bill} from another Gmail — skipped safely to prevent double GST credit."
                    ),
                )
            )
            continue

        result = verify_and_book_purchase_bill(
            draft,
            brand_state=brand_state,
            brand_gstin=brand_gstin,
            booking_date=booking_dt,
        )
        if result.safe_end_state == SafeEndState.AUTO_VERIFIED:
            auto_verified_count += 1
        elif result.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
            hard_blocked_count += 1
        else:
            needs_review_count += 1

        if inv_key:
            seen_invoice_keys[inv_key] = draft.bill_id

        if payload.save_to_workspace:
            store.save_purchase_bill(draft, booking_date=booking_dt, actor="gmail_connector")
            store.save_bill_document(
                draft.bill_id,
                filename=att.filename,
                mime_type=att.mime_type,
                file_bytes=att.file_bytes,
            )
            store.record_gmail_synced_attachment(
                gmail_message_id=att.gmail_message_id,
                gmail_attachment_id=att.gmail_attachment_id,
                sender=att.sender,
                subject=att.subject,
                filename=att.filename,
                bill_id=draft.bill_id,
                account_id=att.account_id,
                actor="gmail_connector",
            )

        if not payload.demo_mode:
            _emit_step(
                f"att_{bill_id}",
                "done" if result.safe_end_state == SafeEndState.AUTO_VERIFIED else "warning",
                f"Imported {result.vendor_name or att.filename}",
                f"Total ₹{result.total_amount} · {result.safe_end_state.value}",
            )

        imported_drafts.append(draft)
        items.append(
            GmailSyncedItem(
                gmail_message_id=att.gmail_message_id,
                gmail_attachment_id=att.gmail_attachment_id,
                account_label=att.account_label,
                sender=att.sender,
                subject=att.subject,
                received_at=att.received_at,
                filename=att.filename,
                bill_id=draft.bill_id,
                status="imported",
                safe_end_state=result.safe_end_state,
                vendor_name=result.vendor_name,
                invoice_no=result.invoice_no,
                total_amount=result.total_amount,
                plain_english_note=result.plain_english_summary,
            )
        )

    batch = (
        reconcile_purchase_bill_batch(
            imported_drafts,
            brand_state=brand_state,
            brand_gstin=brand_gstin,
            booking_date=booking_dt,
        )
        if imported_drafts
        else None
    )

    if hard_blocked_count > 0:
        overall_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif needs_review_count > 0 or (len(imported_drafts) == 0 and unsupported_skipped > 0):
        overall_state = SafeEndState.NEEDS_REVIEW
    else:
        overall_state = SafeEndState.AUTO_VERIFIED

    cross_note = (
        f", {cross_inbox_duplicates} cross-inbox CC duplicate(s) blocked"
        if cross_inbox_duplicates > 0
        else ""
    )
    filtered_note = (
        f", {filtered_out_count} non-GST/irrelevant filtered out"
        if filtered_out_count > 0
        else ""
    )
    if len(imported_drafts) == 0 and filtered_out_count > 0 and duplicate_skipped == 0:
        summary = (
            f"Scanned {emails_scanned} email(s) across {accounts_synced} Gmail inbox(es): "
            f"filtered out {filtered_out_count} non-GST / password-protected / unrelated attachment(s) "
            "(bank statements, loan letters, or proposals) — kept your books clean with 0 junk entries."
        )
    elif len(imported_drafts) == 0 and duplicate_skipped > 0:
        summary = (
            f"Checked {accounts_synced} Gmail inbox(es): all {duplicate_skipped} invoice attachment(s) "
            f"were already imported earlier{filtered_note} — zero duplicate bills or double GST credit created."
        )
    elif len(imported_drafts) == 0 and unsupported_skipped == 0:
        if emails_scanned > 0:
            summary = (
                f"Scanned {emails_scanned} email(s) across {accounts_synced} Gmail inbox(es) "
                f"(last {payload.days_back} days): no supported PDF or photo GST invoice attachments "
                "were found in those emails."
            )
        else:
            summary = (
                f"Checked {accounts_synced} Gmail inbox(es) (last {payload.days_back} days): "
                "no matching GST invoice emails with attachments were found in that window. "
                "Try a wider window (90 days or 1 year) or search by vendor name."
            )
    else:
        summary = (
            f"Scanned {emails_scanned} email(s) across {accounts_synced} Gmail inbox(es): "
            f"imported {len(imported_drafts)} GST invoice(s) ({auto_verified_count} auto-verified, "
            f"{needs_review_count} held for your approval, {hard_blocked_count} blocked, "
            f"{duplicate_skipped} duplicate(s) skipped{filtered_note}{cross_note})."
        )

    return GmailSyncResponse(
        safe_end_state=overall_state,
        mode=mode,
        query_used=query_used,
        accounts_synced=accounts_synced,
        emails_scanned=emails_scanned,
        imported_count=len(imported_drafts),
        duplicate_skipped_count=duplicate_skipped,
        cross_inbox_duplicate_count=cross_inbox_duplicates,
        unsupported_skipped_count=unsupported_skipped,
        filtered_out_count=filtered_out_count,
        needs_review_count=needs_review_count,
        auto_verified_count=auto_verified_count,
        hard_blocked_count=hard_blocked_count,
        saved_to_workspace=payload.save_to_workspace,
        items=tuple(items),
        drafts=tuple(imported_drafts),
        batch=batch,
        plain_english_summary=summary,
    )


@app.post("/api/v1/gmail/sync")
def gmail_sync_endpoint(payload: GmailSyncRequest) -> JSONResponse:
    """Fetch invoice attachments across one or multiple Gmail inboxes, extract, dedup & verify."""
    return _safe_response(_run_gmail_sync(payload))


# --- F05 Endpoints: GSTR-2B JSON ITC Leak Detector & CA Tally XML / Zoho / GSTR-3B Export Pack ---


def _build_approved_sample_drafts() -> list[PurchaseBillDraft]:
    """Return the 6 built-in D2C bills with Queue bills confirmed for GSTR-2B matching."""
    brand_gstin = "27AABCL1234C1Z4"
    gw = AIGateway(offline_mode=True)
    drafts: list[PurchaseBillDraft] = []
    for item in load_sample_purchase_bill_texts():
        draft = extract_purchase_bill(
            raw_text=item["raw_text"],
            filename=item["filename"],
            source=PurchaseBillSource(item["source"]),
            bill_id=item["bill_id"],
            brand_gstin=brand_gstin,
            gateway=gw,
        )
        if draft.bill_id == "BILL-06":
            draft = draft.model_copy(
                update={"invoice_no": "SGP/2627/089", "founder_approved": True}
            )
        elif draft.bill_id in {"BILL-04", "BILL-05"}:
            draft = draft.model_copy(update={"founder_approved": True})
        drafts.append(draft)
    return drafts


@app.get("/api/v1/gstr2b/sample")
def gstr2b_sample_endpoint() -> dict[str, Any]:
    """Reconcile the 6 approved D2C purchase bills against sample Dec 2026 GSTR-2B JSON."""
    brand_state = "MH"
    brand_gstin = "27AABCL1234C1Z4"
    gstr2b_json = load_sample_gstr2b_json()
    drafts = _build_approved_sample_drafts()
    doc = parse_gstr2b_json(gstr2b_json)
    recon = reconcile_gstr2b(
        doc,
        drafts,
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=date(2026, 12, 14),
    )
    return {
        "brand_state": brand_state,
        "brand_gstin": brand_gstin,
        "return_period": doc.return_period or default_return_period(),
        "gstr2b_json": gstr2b_json,
        "drafts": [d.model_dump(mode="json") for d in drafts],
        "recon": recon.model_dump(mode="json"),
    }


@app.post("/api/v1/gstr2b/reconcile")
def reconcile_gstr2b_endpoint(payload: GSTR2BReconRequest) -> JSONResponse:
    """Reconcile purchase bills against uploaded GSTN GSTR-2B JSON string."""
    if len(payload.gstr2b_json.encode("utf-8", errors="replace")) > MAX_GSTR2B_BYTES:
        return _bill_upload_error("GSTR-2B JSON exceeds 10 MB maximum upload limit.")
    doc = parse_gstr2b_json(payload.gstr2b_json)
    recon = reconcile_gstr2b(
        doc,
        payload.bills,
        brand_state=payload.brand_state,
        brand_gstin=payload.brand_gstin,
        booking_date=payload.booking_date,
    )
    return _safe_response(recon)


@app.post("/api/v1/gstr2b/upload")
async def upload_gstr2b_endpoint(
    file: Annotated[UploadFile, File()],
    brand_state: Annotated[str, Form()] = "MH",
    brand_gstin: Annotated[str, Form()] = "",
    bills_json: Annotated[str, Form()] = "",
) -> JSONResponse:
    """Upload a GSTN GSTR-2B .json file and reconcile against purchase bills."""
    filename = (file.filename or "gstr2b.json").strip()
    ext = Path(filename).suffix.lower()
    ct = (file.content_type or "").split(";", 1)[0].strip().lower()
    if ext != ".json":
        return _bill_upload_error(
            f"Unsupported file extension '{ext or filename}'. Upload a GSTN GSTR-2B .json file."
        )
    if ct and ct not in {"application/json", "text/json", "text/plain", "application/octet-stream"}:
        return _bill_upload_error(
            f"Unsupported MIME type '{ct}'. Upload a valid GSTR-2B .json file."
        )

    raw_bytes = await file.read(MAX_GSTR2B_BYTES + 1)
    if not raw_bytes:
        return _bill_upload_error("Uploaded GSTR-2B file is empty.")
    if len(raw_bytes) > MAX_GSTR2B_BYTES:
        return _bill_upload_error("Uploaded GSTR-2B file exceeds 10 MB maximum size.")

    drafts: list[PurchaseBillDraft]
    if bills_json.strip():
        try:
            raw_bills = json.loads(bills_json)
            if not isinstance(raw_bills, list):
                return _bill_upload_error("bills_json must be a JSON array of purchase bills.")
            drafts = [PurchaseBillDraft.model_validate(item) for item in raw_bills]
        except Exception as exc:
            return _bill_upload_error(f"Invalid bills_json payload: {str(exc)[:180]}")
    else:
        drafts = _build_approved_sample_drafts()

    doc = parse_gstr2b_json(raw_bytes.decode("utf-8", errors="replace"))
    recon = reconcile_gstr2b(
        doc,
        drafts,
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=default_today_ist(),
    )
    return _safe_response(recon)


def _generate_ca_pack_artifact(
    *,
    export_format: CAPackFormat,
    company_name: str,
    brand_state: str,
    brand_gstin: str,
    return_period: str,
    bills: list[PurchaseBillDraft] | None,
    gstr2b_json: str,
    booking_date: date | None,
    allow_sample_fallback: bool = True,
) -> tuple[dict[str, Any] | None, str | None]:
    """Build exact CA export payload or return a fail-closed error message."""
    if bills is None:
        active_bills = _build_approved_sample_drafts() if allow_sample_fallback else []
    else:
        active_bills = bills
    batch = reconcile_purchase_bill_batch(
        active_bills,
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=booking_date or default_today_ist(),
    )
    if batch.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
        reason = (
            batch.exceptions[0].narration
            if batch.exceptions
            else "One or more purchase bills have a hard integrity block."
        )
        return None, f"Cannot export CA pack while hard-blocked bills exist: {reason}"

    fallback_period = default_return_period()
    safe_period = (
        "".join(ch for ch in (return_period or fallback_period) if ch.isalnum())
        or fallback_period
    )
    if export_format == CAPackFormat.TALLY_XML:
        xml_text = export_tally_prime_xml(
            list(batch.vouchers),
            company_name=company_name,
        )
        return {
            "export_format": export_format.value,
            "filename": f"lemon_tally_vouchers_{safe_period}.xml",
            "mime_type": "application/xml",
            "vouchers_exported": len(batch.vouchers),
            "balanced": True,
            "content": xml_text,
        }, None

    if export_format == CAPackFormat.ZOHO_CSV:
        csv_text = export_zoho_books_bills_csv(list(batch.bills), posted_only=False)
        return {
            "export_format": export_format.value,
            "filename": f"lemon_zoho_books_bills_{safe_period}.csv",
            "mime_type": "text/csv",
            "vouchers_exported": len(batch.bills),
            "balanced": True,
            "content": csv_text,
        }, None

    raw_2b = gstr2b_json.strip() or (load_sample_gstr2b_json() if allow_sample_fallback else "")
    if not raw_2b:
        return (
            None,
            "Upload your GSTR-2B JSON file from gst.gov.in first before exporting Portal Match CSV or GSTR-3B summary.",
        )
    doc = parse_gstr2b_json(raw_2b)
    recon = reconcile_gstr2b(
        doc,
        list(batch.bills),
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=booking_date or default_today_ist(),
    )
    if recon.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
        reason = (
            recon.exceptions[0].narration
            if recon.exceptions
            else "GSTR-2B reconciliation hit a hard integrity block."
        )
        return None, f"Cannot export GSTR-2B/3B pack: {reason}"

    if export_format == CAPackFormat.GSTR2B_CSV:
        return {
            "export_format": export_format.value,
            "filename": f"lemon_gstr2b_recon_{safe_period}.csv",
            "mime_type": "text/csv",
            "vouchers_exported": len(recon.items),
            "balanced": True,
            "content": export_gstr2b_recon_csv(recon),
        }, None

    summary_obj = export_gstr3b_ca_summary_json(
        recon,
        brand_gstin=brand_gstin,
        return_period=safe_period,
    )
    return {
        "export_format": export_format.value,
        "filename": f"lemon_gstr3b_ca_summary_{safe_period}.json",
        "mime_type": "application/json",
        "vouchers_exported": len(recon.items),
        "balanced": True,
        "content": json.dumps(summary_obj, indent=2),
        "summary": summary_obj,
    }, None


@app.post("/api/v1/export/ca-pack")
def export_ca_pack_endpoint(payload: CAPackExportRequest) -> JSONResponse:
    """Export balanced Tally Prime XML, Zoho Books CSV, GSTR-2B CSV, or GSTR-3B JSON."""
    if len(payload.gstr2b_json.encode("utf-8", errors="replace")) > MAX_GSTR2B_BYTES:
        return _bill_upload_error("GSTR-2B JSON exceeds 10 MB maximum limit.")
    if payload.use_workspace_books:
        store = get_workspace_store()
        ws = store.get_workspace_state()
        real_bills = [b.draft for b in (*ws.verified_bills, *ws.pending_bills)]
        if not real_bills:
            return _bill_upload_error(
                "No bills saved in your workspace yet. Add and verify at least one purchase bill before exporting files for your CA."
            )
        company_name = ws.brand_profile.brand_name
        brand_state = ws.brand_profile.brand_state
        brand_gstin = (
            payload.brand_gstin.strip()
            if payload.brand_gstin.strip() and payload.brand_gstin.strip() != "27AABCL1234C1Z4"
            else ws.brand_profile.brand_gstin.strip()
        )
        if (
            payload.export_format in {CAPackFormat.GSTR2B_CSV, CAPackFormat.GSTR3B_JSON}
            and not brand_gstin
        ):
            return _bill_upload_error(
                "Add your 15-digit GSTIN in Setup → Business Details before exporting GST portal files."
            )
        real_2b = payload.gstr2b_json.strip() or (store.get_latest_gstr2b_json() or "")
        artifact, err = _generate_ca_pack_artifact(
            export_format=payload.export_format,
            company_name=company_name,
            brand_state=brand_state,
            brand_gstin=brand_gstin,
            return_period=payload.return_period,
            bills=real_bills,
            gstr2b_json=real_2b,
            booking_date=payload.booking_date,
            allow_sample_fallback=False,
        )
    else:
        artifact, err = _generate_ca_pack_artifact(
            export_format=payload.export_format,
            company_name=payload.company_name,
            brand_state=payload.brand_state,
            brand_gstin=payload.brand_gstin,
            return_period=payload.return_period,
            bills=payload.bills,
            gstr2b_json=payload.gstr2b_json,
            booking_date=payload.booking_date,
            allow_sample_fallback=True,
        )
    if err or artifact is None:
        return _bill_upload_error(err or "Could not generate CA export pack.")
    return JSONResponse(status_code=200, content=artifact)


@app.get("/api/v1/export/ca-pack/sample/{export_format}")
def export_sample_ca_pack_download(export_format: str) -> Response:
    """Download sample Tally XML, Zoho CSV, GSTR-2B CSV, or GSTR-3B JSON directly."""
    try:
        fmt = CAPackFormat(export_format.strip().lower())
    except ValueError:
        return _bill_upload_error(
            f"Unsupported export format '{export_format}'. Choose tally_xml, zoho_csv, gstr2b_csv, or gstr3b_json."
        )
    artifact, err = _generate_ca_pack_artifact(
        export_format=fmt,
        company_name="Lemon Apparel Studio Pvt. Ltd.",
        brand_state="MH",
        brand_gstin="27AABCL1234C1Z4",
        return_period="122026",
        bills=_build_approved_sample_drafts(),
        gstr2b_json=load_sample_gstr2b_json(),
        booking_date=date(2026, 12, 14),
    )
    if err or artifact is None:
        return _bill_upload_error(err or "Could not generate sample CA pack.")
    return Response(
        content=artifact["content"],
        media_type=artifact["mime_type"],
        headers={
            "Content-Disposition": f'attachment; filename="{artifact["filename"]}"'
        },
    )


# --- F06 Endpoints: Local SQLite Persistence, Approval Cards & Grounded Founder Chat ---


def _build_initial_sample_drafts(brand_gstin: str = "27AABCL1234C1Z4") -> list[PurchaseBillDraft]:
    """Return the 6 scattered D2C sample bills in initial state (3 verified + 3 waiting in queue)."""
    gw = AIGateway(offline_mode=True)
    return [
        extract_purchase_bill(
            raw_text=item["raw_text"],
            filename=item["filename"],
            source=PurchaseBillSource(item["source"]),
            bill_id=item["bill_id"],
            brand_gstin=brand_gstin,
            gateway=gw,
        )
        for item in load_sample_purchase_bill_texts()
    ]


@app.get("/api/v1/workspace/state")
def get_workspace_state_endpoint(
    company_id: str | None = None,
    return_period: str | None = None,
) -> JSONResponse:
    """Return complete persisted SQLite workspace state, optionally scoped by company and return_period."""
    try:
        ws = get_workspace_store().get_workspace_state(
            company_id=company_id,
            return_period=return_period,
        )
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(status_code=200, content=ws.model_dump(mode="json"))


@app.get("/api/v1/workspace/companies")
def list_workspace_companies_endpoint() -> JSONResponse:
    """List all registered companies, active company ID, and per-company GSTINs."""
    store = get_workspace_store()
    companies = store.list_companies()
    active_id = store.get_active_company_id()
    gstins_by_company = {
        comp.company_id: [g.model_dump(mode="json") for g in store.list_company_gstins(comp.company_id)]
        for comp in companies
    }
    return JSONResponse(
        status_code=200,
        content={
            "active_company_id": active_id,
            "companies": [c.model_dump(mode="json") for c in companies],
            "gstins_by_company": gstins_by_company,
        },
    )


@app.post("/api/v1/workspace/companies")
def create_workspace_company_endpoint(payload: CompanyCreateRequest) -> JSONResponse:
    """Create a new company entity in SQLite for multi-company / CA firm isolation."""
    store = get_workspace_store()
    try:
        comp = store.create_company(payload)
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(
        status_code=200,
        content={
            "status": "created",
            "company": comp.model_dump(mode="json"),
        },
    )


@app.post("/api/v1/workspace/companies/{company_id}/activate")
def activate_workspace_company_endpoint(company_id: str) -> JSONResponse:
    """Switch the active workspace company and return its isolated workspace state."""
    store = get_workspace_store()
    try:
        comp = store.set_active_company_id(company_id)
    except ValueError as exc:
        return JSONResponse(
            status_code=404,
            content={"status": "not_found", "error": str(exc)},
        )
    ws = store.get_workspace_state(company_id=comp.company_id)
    return JSONResponse(
        status_code=200,
        content={
            "status": "activated",
            "active_company_id": comp.company_id,
            "company": comp.model_dump(mode="json"),
            "workspace": ws.model_dump(mode="json"),
        },
    )


@app.post("/api/v1/workspace/companies/{company_id}/gstins")
def add_company_gstin_endpoint(
    company_id: str, payload: CompanyGSTINCreateRequest
) -> JSONResponse:
    """Register an additional state GSTIN under a company."""
    store = get_workspace_store()
    try:
        rec = store.add_company_gstin(company_id, payload)
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(
        status_code=200,
        content={
            "status": "added",
            "gstin": rec.model_dump(mode="json"),
        },
    )


@app.post("/api/v1/workspace/companies/{company_id}/gstins/{gstin_id}/activate")
def activate_company_gstin_endpoint(company_id: str, gstin_id: str) -> JSONResponse:
    """Set an existing state GSTIN as primary for the company and refresh workspace state."""
    store = get_workspace_store()
    try:
        rec = store.set_primary_company_gstin(company_id, gstin_id)
    except ValueError as exc:
        return JSONResponse(
            status_code=404,
            content={"status": "not_found", "error": str(exc)},
        )
    ws = store.get_workspace_state(company_id=rec.company_id)
    return JSONResponse(
        status_code=200,
        content={
            "status": "activated",
            "gstin": rec.model_dump(mode="json"),
            "workspace": ws.model_dump(mode="json"),
        },
    )


@app.post("/api/v1/workspace/backup")
def backup_workspace_endpoint(format: str = "zip") -> Response:
    """Create a verified SQLite online backup ZIP + SHA-256 checksum."""
    store = get_workspace_store()
    zip_bytes, meta = store.create_backup_zip()
    if format.strip().lower() == "json":
        return JSONResponse(
            status_code=200,
            content={
                **meta,
                "zip_base64": base64.b64encode(zip_bytes).decode("ascii"),
            },
        )
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{meta["filename"]}"',
            "X-Lemon-Backup-SHA256": str(meta["zip_sha256"]),
            "X-Lemon-DB-SHA256": str(meta["db_sha256"]),
            "X-Lemon-Schema-Version": str(meta["schema_version"]),
        },
    )


@app.post("/api/v1/workspace/restore")
async def restore_workspace_endpoint(
    file: Annotated[UploadFile, File()],
    expected_sha256: Annotated[str, Form()] = "",
) -> JSONResponse:
    """Restore SQLite workspace atomically from a verified Lemon backup ZIP."""
    raw_bytes = await file.read()
    store = get_workspace_store()
    try:
        report = store.restore_from_backup_zip(
            raw_bytes,
            expected_sha256=expected_sha256,
        )
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    ws = store.get_workspace_state()
    return JSONResponse(
        status_code=200,
        content={
            **report,
            "workspace": ws.model_dump(mode="json"),
        },
    )


@app.post("/api/v1/workspace/profile")
def update_workspace_profile_endpoint(payload: BrandProfileUpdateRequest) -> JSONResponse:
    """Update brand profile and deterministically re-verify saved bills/GSTR-2B."""
    if not payload.brand_name.strip():
        return _bill_upload_error("Brand name cannot be blank or whitespace only.")
    store = get_workspace_store()
    try:
        ws = store.update_brand_profile(payload)
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(status_code=200, content=ws.model_dump(mode="json"))


@app.post("/api/v1/workspace/seed-sample")
def seed_sample_workspace_endpoint() -> JSONResponse:
    """Seed Dec 2026 sample D2C sales, 6 purchase bills (3 verified + 3 pending), and GSTR-2B into SQLite."""
    store = get_workspace_store()
    brand_profile = BrandProfile()
    recon_dt = date(2026, 12, 14)

    shopify_csv = (SAMPLE_DIR / "shopify_orders.csv").read_text(encoding="utf-8")
    shiprocket_csv = (SAMPLE_DIR / "shiprocket_shipments.csv").read_text(encoding="utf-8")
    razorpay_csv = (SAMPLE_DIR / "razorpay_settlements.csv").read_text(encoding="utf-8")

    orders = parse_shopify_orders(shopify_csv, default_date=recon_dt)
    shipments = parse_shiprocket_csv(shiprocket_csv, default_date=recon_dt)
    settlements = parse_razorpay_settlement_csv(razorpay_csv, default_date=recon_dt)
    sales_summary = reconcile_d2c_sales(
        orders=orders,
        shipments=shipments,
        settlements=settlements,
        seller_state=brand_profile.brand_state,
        recon_date=recon_dt,
    )

    drafts = _build_initial_sample_drafts(brand_gstin=brand_profile.brand_gstin)
    gstr2b_json = load_sample_gstr2b_json()

    ws = store.seed_workspace(
        brand_profile=brand_profile,
        bills=drafts,
        sales_summary=sales_summary,
        sales_recon_date=recon_dt,
        gstr2b_json=gstr2b_json,
        booking_date=recon_dt,
    )
    return JSONResponse(status_code=200, content=ws.model_dump(mode="json"))


@app.post("/api/v1/workspace/reset")
def reset_workspace_endpoint() -> JSONResponse:
    """Clear saved workspace books, runs, chat, and audit logs cleanly."""
    ws = get_workspace_store().reset_workspace()
    return JSONResponse(status_code=200, content=ws.model_dump(mode="json"))


@app.post("/api/v1/workspace/bills/save")
def save_workspace_bill_endpoint(payload: WorkspaceBillSaveRequest) -> JSONResponse:
    """Save or update a purchase bill draft in SQLite after deterministic verification."""
    store = get_workspace_store()
    try:
        bill_res, ws = store.save_purchase_bill(
            payload.draft,
            booking_date=payload.booking_date,
            return_period=payload.return_period,
            company_id=payload.company_id,
        )
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    if bill_res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        return JSONResponse(
            status_code=200,
            content={
                "status": "auto_verified",
                "safe_end_state": bill_res.safe_end_state.value,
                "bill": bill_res.model_dump(mode="json"),
                "workspace": ws.model_dump(mode="json"),
            },
        )
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": bill_res.safe_end_state.value,
            "bill": bill_res.model_dump(mode="json"),
            "workspace": ws.model_dump(mode="json"),
        },
    )


@app.post("/api/v1/workspace/bills/cleanup-invalid")
def cleanup_invalid_bills_endpoint() -> JSONResponse:
    """Remove failed/unreadable zero-value bill imports cleanly while keeping valid bills and profile."""
    removed, ws = get_workspace_store().cleanup_invalid_bills(actor="founder")
    return JSONResponse(
        status_code=200,
        content={
            "status": "cleaned",
            "removed_count": removed,
            "workspace": ws.model_dump(mode="json"),
        },
    )


@app.get("/api/v1/workspace/bills/{bill_id}/document")
def get_workspace_bill_document_endpoint(bill_id: str) -> Response:
    """Serve stored original PDF/image invoice bytes inline for preview inside To-Do / Money & Tax."""
    doc = get_workspace_store().get_bill_document(bill_id)
    if doc is None:
        return JSONResponse(
            status_code=404,
            content={
                "status": "not_found",
                "error": f"Original invoice file for '{bill_id}' was not saved locally.",
            },
        )
    filename, mime_type, file_bytes = doc
    safe_mime = mime_type if mime_type in ALLOWED_UPLOAD_MIMES else "application/pdf"
    safe_fn = re.sub(r"[^A-Za-z0-9._ -]+", "_", filename).strip() or "invoice.pdf"
    return Response(
        content=file_bytes,
        media_type=safe_mime,
        headers={
            "Content-Disposition": f'inline; filename="{safe_fn}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.delete("/api/v1/workspace/bills/{bill_id}")
def delete_workspace_bill_endpoint(bill_id: str) -> JSONResponse:
    """Remove a saved purchase bill from SQLite without resetting the brand profile."""
    deleted, ws = get_workspace_store().delete_purchase_bill(bill_id)
    if not deleted:
        return JSONResponse(
            status_code=404,
            content={"status": "not_found", "error": f"Bill '{bill_id}' was not found."},
        )
    return JSONResponse(
        status_code=200,
        content={
            "status": "deleted",
            "safe_end_state": ws.safe_end_state.value,
            "bill_id": bill_id.strip(),
            "workspace": ws.model_dump(mode="json"),
        },
    )


@app.post("/api/v1/workspace/bills/{bill_id}/approve")
def approve_workspace_bill_endpoint(
    bill_id: str, payload: WorkspaceBillApproveRequest
) -> JSONResponse:
    """Edit and verify/approve a saved bill in SQLite, enforcing all non-bypassable tax guards."""
    store = get_workspace_store()
    try:
        bill_res, ws, err = store.approve_or_update_bill(bill_id, payload)
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    if err is not None or bill_res is None:
        return JSONResponse(
            status_code=404,
            content={
                "status": "not_found",
                "error": err or f"Bill '{bill_id}' was not found.",
            },
        )
    if bill_res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        return JSONResponse(
            status_code=200,
            content={
                "status": "auto_verified",
                "safe_end_state": bill_res.safe_end_state.value,
                "bill": bill_res.model_dump(mode="json"),
                "workspace": ws.model_dump(mode="json"),
            },
        )
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": bill_res.safe_end_state.value,
            "bill": bill_res.model_dump(mode="json"),
            "workspace": ws.model_dump(mode="json"),
        },
    )


@app.get("/api/v1/fx/usd-inr")
def lookup_usd_inr_endpoint(as_of: date | None = None) -> JSONResponse:
    """Return CGST Rule 34(2) compliant historical/reference USD-to-INR exchange rate."""
    quote = lookup_usd_inr_rate(as_of)
    return JSONResponse(
        status_code=200,
        content={
            "rate": str(quote.rate),
            "requested_date": quote.requested_date.isoformat(),
            "effective_date": quote.effective_date.isoformat(),
            "source_label": quote.source_label,
            "is_live_reference": quote.is_live_reference,
            "legal_basis": quote.legal_basis,
        },
    )


@app.post("/api/v1/workspace/bills/{bill_id}/refresh-fx")
def refresh_bill_fx_endpoint(bill_id: str) -> JSONResponse:
    """Populate a foreign USD bill with the Rule 34(2) exchange rate for its Time of Supply date without auto-approving."""
    store = get_workspace_store()
    target_id = bill_id.strip()
    existing = next((d for d in store.get_saved_drafts() if d.bill_id == target_id), None)
    if existing is None:
        return JSONResponse(
            status_code=404,
            content={
                "status": "not_found",
                "error": f"Bill '{target_id}' was not found.",
            },
        )
    if existing.usd_amount <= Decimal("0.00"):
        return _bill_upload_error("Only foreign USD bills require an exchange rate lookup.")

    quote = lookup_usd_inr_rate(existing.invoice_date)
    req = WorkspaceBillApproveRequest(
        fx_rate=quote.rate,
        fx_rate_source=quote.source_label,
        fx_rate_date=quote.effective_date,
        founder_approved=existing.founder_approved,
    )
    bill_res, ws, err = store.approve_or_update_bill(
        target_id,
        req,
        actor="rule34_fx_lookup",
    )
    if err is not None or bill_res is None:
        return JSONResponse(
            status_code=404,
            content={
                "status": "not_found",
                "error": err or f"Bill '{target_id}' was not found.",
            },
        )
    return JSONResponse(
        status_code=200,
        content={
            "status": "updated",
            "safe_end_state": bill_res.safe_end_state.value,
            "quote": {
                "rate": str(quote.rate),
                "requested_date": quote.requested_date.isoformat(),
                "effective_date": quote.effective_date.isoformat(),
                "source_label": quote.source_label,
                "is_live_reference": quote.is_live_reference,
                "legal_basis": quote.legal_basis,
            },
            "bill": bill_res.model_dump(mode="json"),
            "workspace": ws.model_dump(mode="json"),
        },
    )


@app.post("/api/v1/workspace/sales/save")
def save_workspace_sales_endpoint(payload: SalesReconRequest) -> JSONResponse:
    """Reconcile D2C sales CSVs and persist summary in SQLite."""
    store = get_workspace_store()
    effective_recon_date = payload.recon_date or date.today()
    try:
        normalize_return_period(payload.return_period)
        sku_overrides = store.get_sku_hsn_override_map(company_id=payload.company_id)
        orders = parse_shopify_orders(payload.shopify_csv, default_date=payload.recon_date)
        shipments = parse_shiprocket_csv(payload.shiprocket_csv, default_date=payload.recon_date)
        settlements = parse_razorpay_settlement_csv(
            payload.razorpay_csv,
            default_date=payload.recon_date,
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": "hard_integrity_block",
                "error": str(exc),
            },
        )
    summary = reconcile_d2c_sales(
        orders=orders,
        shipments=shipments,
        settlements=settlements,
        seller_state=payload.seller_state,
        recon_date=effective_recon_date,
        cn_number_allocator=store.make_credit_note_allocator(company_id=payload.company_id),
        sku_overrides=sku_overrides,
    )
    store.save_sales_recon(
        summary,
        seller_state=payload.seller_state,
        recon_date=effective_recon_date,
        return_period=payload.return_period,
        company_id=payload.company_id,
    )
    ws = store.get_workspace_state(
        company_id=payload.company_id,
        return_period=payload.return_period,
    )
    if summary.safe_end_state == SafeEndState.AUTO_VERIFIED:
        return JSONResponse(
            status_code=200,
            content={
                "status": "auto_verified",
                "safe_end_state": summary.safe_end_state.value,
                "summary": summary.model_dump(mode="json"),
                "workspace": ws.model_dump(mode="json"),
            },
        )
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": summary.safe_end_state.value,
            "summary": summary.model_dump(mode="json"),
            "workspace": ws.model_dump(mode="json"),
        },
    )


@app.post("/api/v1/workspace/gstr2b/save")
def save_workspace_gstr2b_endpoint(payload: GSTR2BReconRequest) -> JSONResponse:
    """Reconcile GSTR-2B JSON against explicit or saved SQLite bills and persist run."""
    if len(payload.gstr2b_json.encode("utf-8", errors="replace")) > MAX_GSTR2B_BYTES:
        return _bill_upload_error("GSTR-2B JSON exceeds 10 MB maximum upload limit.")
    store = get_workspace_store()
    profile = store.get_brand_profile(company_id=payload.company_id)
    active_state = payload.brand_state or profile.brand_state
    active_gstin = payload.brand_gstin.strip().upper() or profile.brand_gstin
    active_bills = (
        payload.bills
        if len(payload.bills) > 0
        else store.get_saved_drafts(company_id=payload.company_id)
    )

    doc = parse_gstr2b_json(payload.gstr2b_json)
    recon = reconcile_gstr2b(
        doc,
        active_bills,
        brand_state=active_state,
        brand_gstin=active_gstin,
        booking_date=payload.booking_date or default_today_ist(),
        scope_to_return_period=True,
    )
    store.save_gstr2b_recon(
        payload.gstr2b_json,
        recon,
        return_period=doc.return_period or None,
        company_id=payload.company_id,
    )
    ws = store.get_workspace_state(company_id=payload.company_id)
    if recon.safe_end_state == SafeEndState.AUTO_VERIFIED:
        return JSONResponse(
            status_code=200,
            content={
                "status": "auto_verified",
                "safe_end_state": recon.safe_end_state.value,
                "recon": recon.model_dump(mode="json"),
                "workspace": ws.model_dump(mode="json"),
            },
        )
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": recon.safe_end_state.value,
            "recon": recon.model_dump(mode="json"),
            "workspace": ws.model_dump(mode="json"),
        },
    )


@app.post("/api/v1/chat/ask")
def ask_founder_chat_endpoint(payload: ChatAskRequest) -> JSONResponse:
    """Answer a plain-English founder question grounded in saved SQLite numbers and persist chat."""
    clean_question = payload.question.strip()
    if not clean_question:
        return _bill_upload_error("Please enter a plain-English question first.")
    store = get_workspace_store()
    ws = store.get_workspace_state()
    reply = answer_founder_question(ws, clean_question)
    user_msg, asst_msg = store.append_chat_exchange(
        clean_question,
        reply.content,
        mode=reply.mode,
        citations=reply.citations,
        ai_cost_inr=reply.ai_cost_inr,
    )
    resp_model = ChatAskResponse(
        safe_end_state=ws.safe_end_state,
        user_message=user_msg,
        assistant_message=asst_msg,
        pending_approval_count=ws.pending_approval_count,
        suggested_questions=DEFAULT_SUGGESTIONS,
    )
    return JSONResponse(status_code=200, content=resp_model.model_dump(mode="json"))


# --- Founder-First Plain-English Endpoints (/api/v1/founder/inbox & /api/v1/founder/assist) ---


@app.get("/api/v1/founder/inbox")
def get_founder_inbox_endpoint(
    company_id: str | None = None,
    return_period: str | None = None,
) -> JSONResponse:
    """Return prioritized, jargon-free To-Do items & monthly snapshot from SQLite workspace."""
    try:
        ws = get_workspace_store().get_workspace_state(
            company_id=company_id,
            return_period=return_period,
        )
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    inbox = build_founder_inbox(ws)
    return JSONResponse(status_code=200, content=inbox.model_dump(mode="json"))


def _extract_price_and_discount(text: str) -> tuple[Decimal, Decimal, Decimal] | None:
    """Extract (mrp, discount_amt, discount_pct) from natural-language price queries using Decimal only."""
    cleaned = text.replace(",", "")
    pct_match = re.search(r"([0-9]+(?:\.[0-9]+)?)\s*(?:%|percent\b)", cleaned, re.I)
    pct = Decimal(pct_match.group(1)) if pct_match else Decimal("0.00")

    # Remove percentage expression before scanning Rupee numbers
    without_pct = re.sub(r"[0-9]+(?:\.[0-9]+)?\s*(?:%|percent\b)", " ", cleaned, flags=re.I)
    nums = [
        Decimal(m)
        for m in re.findall(r"(?:₹|rs\.?\s*)?([0-9]+(?:\.[0-9]{1,2})?)", without_pct, re.I)
        if Decimal(m) >= Decimal("100") and Decimal(m) <= Decimal("1000000")
    ]
    if not nums:
        return None
    mrp = nums[0].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if pct > Decimal("0.00") and pct < Decimal("100.00"):
        disc_amt = (mrp * pct / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return mrp, disc_amt, pct
    if len(nums) >= 2 and nums[1] < mrp:
        disc_amt = nums[1].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return mrp, disc_amt, Decimal("0.00")
    return mrp, Decimal("0.00"), Decimal("0.00")


_GMAIL_SEARCH_STOPWORDS = frozenset(
    {
        "fetch",
        "pull",
        "sync",
        "search",
        "find",
        "get",
        "check",
        "import",
        "scan",
        "look",
        "show",
        "list",
        "read",
        "from",
        "in",
        "on",
        "of",
        "for",
        "to",
        "by",
        "with",
        "my",
        "our",
        "the",
        "a",
        "an",
        "all",
        "any",
        "new",
        "recent",
        "latest",
        "older",
        "last",
        "past",
        "this",
        "that",
        "it",
        "me",
        "please",
        "can",
        "you",
        "could",
        "days",
        "day",
        "week",
        "month",
        "months",
        "year",
        "years",
        "gmail",
        "email",
        "emails",
        "inbox",
        "inboxes",
        "mail",
        "account",
        "accounts",
        "invoice",
        "invoices",
        "bill",
        "bills",
        "receipt",
        "receipts",
        "pdf",
        "pdfs",
        "photo",
        "photos",
        "attachment",
        "attachments",
        "purchase",
        "purchases",
        "sales",
        "vendor",
        "supplier",
        "suppliers",
        "and",
        "or",
    }
)


def _extract_gmail_days_back(q_lower: str) -> int:
    day_match = re.search(r"\b(\d{1,3})\s*(?:days?|d)\b", q_lower)
    if day_match:
        return max(1, min(int(day_match.group(1)), 365))
    if any(k in q_lower for k in ("year", "12 months", "365")):
        return 365
    if "6 months" in q_lower:
        return 180
    if "3 months" in q_lower or "quarter" in q_lower:
        return 90
    if "2 months" in q_lower:
        return 60
    if "week" in q_lower:
        return 7
    if "older" in q_lower or "all time" in q_lower:
        return 90
    return 30


def _extract_gmail_search_keyword(clean_q: str) -> str:
    stripped = re.sub(
        r"\b(?:last|past|for|in)?\s*\d+\s*(?:days?|d|weeks?|months?|years?)\b",
        " ",
        clean_q,
        flags=re.I,
    )
    cleaned = re.sub(r"[^a-zA-Z0-9\s._@-]+", " ", stripped)
    tokens = [
        tok
        for tok in cleaned.split()
        if len(tok) >= 2 and not tok.isdigit() and tok.lower() not in _GMAIL_SEARCH_STOPWORDS
    ]
    return " ".join(tokens[:4])[:80]


def _execute_founder_assist(
    payload: FounderAssistRequest,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> FounderAssistResponse:
    """Route plain-English founder requests to deterministic checks, Gmail sync, or workspace chat."""
    def _emit_step(step_id: str, status: str, title: str, detail: str = "") -> None:
        if on_progress is not None:
            on_progress(
                {
                    "type": "step",
                    "id": step_id,
                    "status": status,
                    "title": title,
                    "detail": detail,
                }
            )

    clean_q = payload.question.strip()
    store = get_workspace_store()
    ws = store.get_workspace_state()
    q_lower = clean_q.lower()
    _emit_step("understand", "done", "Understood your request", clean_q[:100])

    # 1. Explicit 15-character GSTIN check
    gstin_match = re.search(r"\b[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b", clean_q.upper())
    if gstin_match and any(k in q_lower for k in ("check", "valid", "verify", "gstin", "number")):
        gstin_val = gstin_match.group(0)
        _emit_step("gstin", "running", f"Checking GSTIN {gstin_val}", "Running Mod-36 checksum & state code validation")
        g_res = validate_gstin(gstin_val)
        _emit_step("gstin", "done", f"Validated GSTIN {gstin_val}", g_res.state_name or g_res.state_code or "Checked")
        reply_txt = (
            f"Yes, {gstin_val} is a valid GST number registered in {g_res.state_name or g_res.state_code}."
            if g_res.valid
            else f"{gstin_val} does not look valid ({g_res.error}). Ask your supplier to double-check it."
        )
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_gstin_check")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED if g_res.valid else SafeEndState.NEEDS_REVIEW,
            reply=reply_txt,
            mode="deterministic_gstin_check",
            card_type="gstin_check",
            card_data=g_res.model_dump(mode="json"),
            ca_details=f"GSTN Mod-36 checksum validation for {gstin_val} ({g_res.state_code}).",
            pending_approval_count=ws.pending_approval_count,
        )

    # 2. Explicit foreign USD bill calculation (e.g. "$39 Shopify bill" or "49 USD")
    usd_match = re.search(
        r"(?:\$\s*([0-9]+(?:\.[0-9]+)?)|([0-9]+(?:\.[0-9]+)?)\s*usd\b)",
        clean_q,
        re.I,
    )
    if usd_match:
        usd_val = Decimal(usd_match.group(1) or usd_match.group(2)).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        fx_rate = Decimal("85.00")
        if usd_val > Decimal("0.00") and usd_val <= Decimal("1000000.00"):
            _emit_step("rcm", "running", f"Computing 18% Reverse Charge on ${usd_val}", "Using exact Decimal rupee arithmetic")
            rcm_tax = compute_rcm_igst(usd_val, fx_rate)
            inr_val = (usd_val * fx_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            _emit_step("rcm", "done", "Computed RCM tax pass-through", f"₹{rcm_tax} payable & claimable back (net ₹0)")
            reply_txt = (
                f"On a ${usd_val} foreign software bill (about ₹{inr_val} at ₹{fx_rate}/USD), "
                f"you pay ₹{rcm_tax} GST and claim the exact same ₹{rcm_tax} right back — "
                "so your net extra tax cost is ₹0."
            )
            store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_rcm_check")
            return FounderAssistResponse(
                safe_end_state=SafeEndState.AUTO_VERIFIED,
                reply=reply_txt,
                mode="deterministic_rcm_check",
                card_type="rcm_check",
                card_data={
                    "usd_amount": str(usd_val),
                    "fx_rate": str(fx_rate),
                    "inr_value": str(inr_val),
                    "rcm_igst_18": str(rcm_tax),
                },
                ca_details=(
                    f"18% Reverse Charge IGST under Sec 5(3) IGST Act: report ₹{rcm_tax} in "
                    f"GSTR-3B Table 3.1(d) and claim ₹{rcm_tax} ITC in Table 4(A)(3)."
                ),
                suggested_followups=(
                    "Can I claim GST on our team lunch bill?",
                    "What needs my approval right now?",
                ),
                pending_approval_count=ws.pending_approval_count,
            )

    # 3. Price / Discount / Coupon Cliff check
    has_price_intent = any(
        k in q_lower
        for k in (
            "discount",
            "off",
            "coupon",
            "cliff",
            "dead zone",
            "mrp",
            "price",
            "jacket",
            "hoodie",
            "tee",
            "kurta",
            "shirt",
            "apparel",
        )
    )
    if has_price_intent:
        extracted = _extract_price_and_discount(clean_q)
        if extracted is not None:
            mrp, disc_amt, disc_pct = extracted
            buyer_state = ws.brand_profile.brand_state if "same state" in q_lower else "KA"
            _emit_step("price", "running", "Checking GST 2.0 apparel slab", f"MRP ₹{mrp}, discount ₹{disc_amt}")
            gst_res = compute_apparel_gst(
                mrp=mrp,
                discount=disc_amt,
                seller_state=ws.brand_profile.brand_state,
                buyer_state=buyer_state,
            )
            rate_pct = (gst_res.gst_rate * Decimal("100")).quantize(Decimal("1"))
            is_cliff = bool(gst_res.metadata.get("coupon_cliff"))
            is_dead = bool(gst_res.metadata.get("dead_zone"))
            _emit_step(
                "price",
                "warning" if (is_cliff or is_dead) else "done",
                f"Slab {rate_pct}% verified on ₹{gst_res.paid_amount}",
                "Discount trap detected" if is_cliff else ("Dead zone warning" if is_dead else "No discount trap"),
            )
            if is_cliff:
                reply_txt = (
                    f"Heads up — discounting ₹{mrp} down to ₹{gst_res.paid_amount} drops the legal GST "
                    f"rate from 18% to {rate_pct}%. If your Shopify store stays set to 18%, you could "
                    f"accidentally over-collect ₹{gst_res.over_tax_risk} tax per unit."
                )
            elif is_dead:
                reply_txt = (
                    f"₹{gst_res.paid_amount} lands in the tricky ₹2,625–₹2,950 pricing dead zone. "
                    "Price it at ₹2,625 to keep 5% GST, or ₹2,951+ for clean 18% GST."
                )
            else:
                reply_txt = (
                    f"Looks clean! Selling at ₹{gst_res.paid_amount} sits neatly in the {rate_pct}% GST "
                    f"slab (₹{gst_res.total_tax} tax on ₹{gst_res.taxable_value} base price) with no discount trap."
                )
            store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_price_check")
            return FounderAssistResponse(
                safe_end_state=gst_res.safe_end_state,
                reply=reply_txt,
                mode="deterministic_price_check",
                card_type="price_check",
                card_data={
                    "mrp": str(mrp),
                    "discount_amt": str(disc_amt),
                    "discount_pct": str(disc_pct),
                    "paid_amount": str(gst_res.paid_amount),
                    "taxable_value": str(gst_res.taxable_value),
                    "gst_rate_pct": str(rate_pct),
                    "total_tax": str(gst_res.total_tax),
                    "over_tax_risk": str(gst_res.over_tax_risk),
                    "coupon_cliff": is_cliff,
                    "dead_zone": is_dead,
                    "seller_state": ws.brand_profile.brand_state,
                    "buyer_state": buyer_state,
                },
                ca_details=(
                    "GST 2.0 Apparel Rule (Notification 09/2025-CT(R), threshold ₹2,500 pre-tax / ₹2,625 MRP); "
                    + (" ".join(gst_res.warnings) if gst_res.warnings else "Clean slab calculation.")
                ),
                suggested_followups=(
                    "Check ₹2,625 apparel price",
                    "What needs my approval right now?",
                ),
                pending_approval_count=ws.pending_approval_count,
            )

    # 4. Product HSN / Tax Rate lookup
    if any(k in q_lower for k in ("hsn", "tax rate for", "gst rate on", "gst on ", "slab for")):
        kw = re.sub(
            r"\b(what|is|the|hsn|code|gst|tax|rate|slab|for|on|of|a|an|in|india)\b",
            " ",
            q_lower,
        )
        kw_clean = " ".join(kw.split()).strip(" ?!.")
        _emit_step("hsn", "running", f"Looking up GST 2.0 HSN rate for '{kw_clean}'", "")
        matches = search_hsn_catalog(kw_clean)[:5] if kw_clean else []
        if matches:
            top = matches[0]
            rate_str = (
                "5% under ₹2,500 / 18% above"
                if top.rate_rule == "value_threshold_2500"
                else f"{(top.flat_rate * Decimal('100')).quantize(Decimal('1'))}%"
            )
            _emit_step("hsn", "done", f"Found {len(matches)} matching HSN code(s)", f"HSN {top.code} ({rate_str})")
            reply_txt = f"Found {len(matches)} matching product type(s). Most relevant: {top.description} ({rate_str})."
            store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_hsn_lookup")
            return FounderAssistResponse(
                safe_end_state=SafeEndState.AUTO_VERIFIED,
                reply=reply_txt,
                mode="deterministic_hsn_lookup",
                card_type="hsn_lookup",
                card_data={
                    "query": kw_clean,
                    "entries": [e.model_dump(mode="json") for e in matches],
                },
                ca_details="Notification No. 09/2025-CT(R) (GST 2.0) & May 2025 Table 12 HSN Master.",
                pending_approval_count=ws.pending_approval_count,
            )
        _emit_step("hsn", "skipped", "No exact catalog match; checking workspace chat", "")

    # 5. Cleanup failed/unreadable bill imports shortcut
    if any(
        k in q_lower
        for k in ("clear failed", "clean failed", "cleanup bills", "clean up bills", "remove junk bills")
    ):
        _emit_step("cleanup", "running", "Scanning workspace for failed/unreadable imports", "")
        removed, ws = store.cleanup_invalid_bills(actor="founder")
        _emit_step("cleanup", "done", f"Removed {removed} failed bill import(s)", f"{ws.total_bills} valid bill(s) kept")
        reply_txt = (
            f"Cleaned up {removed} unreadable or zero-value bill import(s) from your workspace. "
            f"You now have {ws.pending_approval_count} bill(s) awaiting review."
            if removed > 0
            else "No unreadable or zero-value failed imports were found — your To-Do list is clean."
        )
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_cleanup")
        return FounderAssistResponse(
            safe_end_state=ws.safe_end_state,
            reply=reply_txt,
            mode="deterministic_cleanup",
            card_type="pending_approvals" if ws.pending_approval_count > 0 else "",
            card_data=(
                {
                    "pending_count": ws.pending_approval_count,
                    "items": [
                        {
                            "bill_id": b.bill_id,
                            "vendor_name": b.result.vendor_name or b.bill_id,
                            "total_amount": str(b.result.total_amount),
                        }
                        for b in ws.pending_bills[:3]
                    ],
                }
                if ws.pending_approval_count > 0
                else {}
            ),
            pending_approval_count=ws.pending_approval_count,
        )

    # 5a. Guided flow shortcuts (CA Pack, Launch, Filing, Gov Portal)
    if any(k in q_lower for k in ("send to ca", "send clean files", "tally", "zoho", "ca pack", "export for ca")):
        has_books = ws.total_bills > 0
        _emit_step(
            "ca_pack",
            "done" if has_books else "warning",
            f"Checked {ws.brand_profile.brand_name} books",
            f"{ws.total_bills} saved bill(s)" if has_books else "No bills saved yet",
        )
        reply_txt = (
            "Your accounting files are ready to send to your CA with zero manual cleanup. "
            "Pick a format below to download right away."
            if has_books
            else "You haven't added any bills yet. Drop a purchase bill PDF/photo or upload your sales files first, and I'll prepare clean Tally, Zoho, and GST files for your CA."
        )
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_shortcut")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED if has_books else SafeEndState.NEEDS_REVIEW,
            reply=reply_txt,
            mode="deterministic_shortcut",
            card_type="ca_pack",
            card_data={
                "brand_name": ws.brand_profile.brand_name,
                "has_books": has_books,
                "has_gstr2b": ws.latest_gstr2b_recon is not None,
                "has_gstin": bool(ws.brand_profile.brand_gstin.strip()),
            },
            ca_details="Generates Tally Prime XML, Zoho Books CSV, GSTR-2B recon CSV, or GSTR-3B JSON.",
            pending_approval_count=ws.pending_approval_count,
        )

    if any(k in q_lower for k in ("start a brand", "new brand", "udyam", "trademark", "register gst")):
        _emit_step("launch", "done", "Prepared Brand Launch Toolkit", "")
        reply_txt = (
            "I can walk you through starting your brand step by step — choosing the right business "
            "category, checking your GST documents, pricing products safely, and screening a brand name."
        )
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_shortcut")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            reply=reply_txt,
            mode="deterministic_shortcut",
            card_type="launch_helper",
            card_data={},
            ca_details="Covers Udyam MSME NIC 2008, REG-01 CBIC 03/2025 readiness, GST 2.0 pricing, and Nice classes.",
            pending_approval_count=ws.pending_approval_count,
        )

    if any(k in q_lower for k in ("close this month", "file gst", "monthly filing", "gstr-3b", "gstr-1")):
        _emit_step("filing", "done", "Prepared Monthly Filing workflow", "")
        reply_txt = (
            "Let's close your month in 3 calm steps: check your sales & bills, review supplier bills "
            "before the 14th, and prepare your return or send it to your CA."
        )
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_shortcut")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            reply=reply_txt,
            mode="deterministic_shortcut",
            card_type="filing_wizard",
            card_data={},
            ca_details="Guided GSTR-1 / 1A / IMS->2B / GSTR-3B Rule 88A & Rule 26(1) preparation.",
            pending_approval_count=ws.pending_approval_count,
        )

    if any(k in q_lower for k in ("government website", "gst portal", "mca portal", "browser co-pilot")):
        _emit_step("copilot", "done", "Prepared Guided Website Co-Pilot", "")
        reply_txt = (
            "I can help guide you step by step on GST, Udyam, or Trademark government websites — "
            "and I always pause for you to enter OTPs, passwords, or CAPTCHAs yourself."
        )
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_shortcut")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED,
            reply=reply_txt,
            mode="deterministic_shortcut",
            card_type="browser_copilot",
            card_data={},
            ca_details="Playwright Guided Co-Pilot with fail-closed Human Pause Gates on auth/OTP/CAPTCHA.",
            pending_approval_count=ws.pending_approval_count,
        )

    # 5b. Gmail sync or connect shortcut
    mentions_gmail = "gmail" in q_lower or (
        any(k in q_lower for k in ("email", "inbox", "mail"))
        and any(
            k in q_lower
            for k in (
                "fetch",
                "sync",
                "pull",
                "search",
                "find",
                "connect",
                "invoice",
                "bill",
                "receipt",
                "import",
                "scan",
                "get",
                "check",
            )
        )
    )
    mentions_pull_bills = any(
        k in q_lower for k in ("pull", "fetch", "sync", "import", "scan", "search", "find")
    ) and any(
        k in q_lower for k in ("invoice", "invoices", "bill", "bills", "receipt", "receipts")
    )
    if mentions_gmail or mentions_pull_bills:
        _emit_step("gmail_conn", "running", "Checking Gmail connection status", "")
    g_status = (
        get_gmail_client().get_connection_status()
        if (mentions_gmail or mentions_pull_bills)
        else None
    )
    if g_status is not None and (mentions_gmail or (mentions_pull_bills and g_status.connected)):
        wants_manage = any(
            k in q_lower
            for k in (
                "connect another",
                "add another",
                "connect gmail",
                "link gmail",
                "disconnect",
                "remove gmail",
                "setup gmail",
                "set up gmail",
                "manage gmail",
                "manage inbox",
            )
        )
        if g_status.connected and not wants_manage:
            days_back = _extract_gmail_days_back(q_lower)
            search_kw = _extract_gmail_search_keyword(clean_q)
            _emit_step(
                "gmail_conn",
                "done",
                f"Connected to {g_status.connected_accounts_count} Gmail inbox(es)",
                f"Window: last {days_back} days" + (f" · Filter: {search_kw}" if search_kw else ""),
            )
            sync_res = _run_gmail_sync(
                GmailSyncRequest(
                    days_back=days_back,
                    max_emails=15,
                    custom_query=search_kw,
                    demo_mode=False,
                    save_to_workspace=True,
                ),
                on_progress=on_progress,
            )
            ws = store.get_workspace_state()
            if sync_res.imported_count == 0 and days_back < 90:
                followups: tuple[str, ...] = (
                    "Fetch invoices from my Gmail from last 90 days",
                    "Fetch invoices from my Gmail from last 1 year",
                )
            elif sync_res.needs_review_count > 0:
                followups = (
                    "What needs my approval right now?",
                    "Fetch invoices from my Gmail from last 90 days",
                )
            else:
                followups = (
                    "What needs my approval right now?",
                    "Send clean files to my CA",
                )

            store.append_chat_exchange(
                clean_q,
                sync_res.plain_english_summary,
                mode="deterministic_gmail_sync",
            )
            return FounderAssistResponse(
                safe_end_state=sync_res.safe_end_state,
                reply=sync_res.plain_english_summary,
                mode="deterministic_gmail_sync",
                card_type="gmail_sync_result",
                card_data={
                    "accounts_synced": sync_res.accounts_synced,
                    "emails_scanned": sync_res.emails_scanned,
                    "imported_count": sync_res.imported_count,
                    "duplicate_skipped_count": sync_res.duplicate_skipped_count,
                    "unsupported_skipped_count": sync_res.unsupported_skipped_count,
                    "filtered_out_count": sync_res.filtered_out_count,
                    "needs_review_count": sync_res.needs_review_count,
                    "auto_verified_count": sync_res.auto_verified_count,
                    "hard_blocked_count": sync_res.hard_blocked_count,
                    "days_back": days_back,
                    "search_filter": search_kw,
                    "query_used": sync_res.query_used,
                    "items": [
                        {
                            "bill_id": it.bill_id,
                            "vendor_name": it.vendor_name,
                            "invoice_no": it.invoice_no,
                            "filename": it.filename,
                            "subject": it.subject,
                            "status": it.status,
                            "safe_end_state": it.safe_end_state.value,
                            "total_amount": str(it.total_amount),
                            "plain_english_note": it.plain_english_note,
                        }
                        for it in sync_res.items[:15]
                    ],
                },
                ca_details=(
                    f"Read-only Composio Gmail sync ({sync_res.query_used}) across "
                    f"{sync_res.accounts_synced} inbox(es) with GST & company screening."
                ),
                suggested_followups=followups,
                pending_approval_count=ws.pending_approval_count,
            )

        _emit_step(
            "gmail_conn",
            "done" if g_status.connected else "warning",
            "Checked Gmail connection",
            "Connected" if g_status.connected else "Sign-in or Setup needed",
        )
        if g_status.connected:
            reply_txt = (
                f"Your Gmail inbox is connected ({g_status.connected_accounts_count} account(s)). "
                "You can pull bills right here in chat or manage connected inboxes in Setup."
            )
            g_data: dict[str, Any] = {
                "configured": True,
                "connected": True,
                "accounts": [a.model_dump(mode="json") for a in g_status.connected_accounts],
            }
        elif g_status.configured:
            reply_txt = (
                "Your Gmail connector is ready! Sign in with Google (read-only) so Lemon can "
                "automatically fetch invoice attachments."
            )
            g_data = {"configured": True, "connected": False}
        else:
            reply_txt = (
                "Gmail auto-fetch needs a free COMPOSIO_API_KEY added to your local .env file "
                "(one-time setup). Until then, you can drop any bill PDF, photo, or CSV directly into this chat."
            )
            g_data = {
                "configured": False,
                "connected": False,
                "setup_steps": list(g_status.setup_steps),
            }
        store.append_chat_exchange(clean_q, reply_txt, mode="deterministic_gmail_status")
        return FounderAssistResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED if g_status.connected else SafeEndState.NEEDS_REVIEW,
            reply=reply_txt,
            mode="deterministic_gmail_status",
            card_type="gmail_connect",
            card_data=g_data,
            ca_details="Read-only Composio Gmail allowlist (GMAIL_FETCH_EMAILS, GMAIL_GET_ATTACHMENT, GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID only).",
            pending_approval_count=ws.pending_approval_count,
        )

    # 6. Default grounded workspace chat
    _emit_step(
        "ws_read",
        "running",
        f"Checking {ws.brand_profile.brand_name} workspace",
        f"{ws.total_bills} saved bill(s) · {ws.pending_approval_count} awaiting review",
    )
    reply = answer_founder_question(ws, clean_q)
    _emit_step(
        "ws_read",
        "done",
        "Grounded answer ready",
        f"Verified against {ws.brand_profile.brand_name} SQLite books",
    )
    reply_content = reply.content
    empty_real_workspace = False
    if "Load Sample Brand Workspace" in reply_content and not ws.seeded:
        reply_content = (
            f"Your workspace for {ws.brand_profile.brand_name} doesn't have any saved bills or "
            "sales files yet — so I won't guess any totals. Drop a purchase bill PDF/photo or sales "
            "CSV right here, or open Setup to connect Gmail."
        )
        empty_real_workspace = True
    store.append_chat_exchange(
        clean_q,
        reply_content,
        mode=reply.mode,
        citations=reply.citations,
        ai_cost_inr=reply.ai_cost_inr,
    )
    show_pending_card = ws.pending_approval_count > 0 and any(
        k in q_lower for k in ("approv", "pending", "todo", "to-do", "waiting", "review")
    )
    return FounderAssistResponse(
        safe_end_state=ws.safe_end_state,
        reply=reply_content,
        mode=reply.mode,
        citations=reply.citations,
        card_type=(
            "pending_approvals"
            if show_pending_card
            else ("empty_books_actions" if empty_real_workspace else "")
        ),
        card_data={
            "pending_count": ws.pending_approval_count,
            "items": [
                {
                    "bill_id": b.bill_id,
                    "vendor_name": b.result.vendor_name or b.bill_id,
                    "total_amount": str(b.result.total_amount),
                }
                for b in ws.pending_bills[:3]
            ],
        }
        if show_pending_card
        else {},
        ca_details=(
            " | ".join(f"{c.label}: {c.value} ({c.source})" for c in reply.citations)
            if reply.citations
            else ""
        ),
        suggested_followups=reply.suggested_questions[:3],
        pending_approval_count=ws.pending_approval_count,
    )


@app.post("/api/v1/founder/assist")
def founder_assist_endpoint(payload: FounderAssistRequest) -> JSONResponse:
    """Route plain-English founder requests to deterministic checks or grounded SQLite chat."""
    if not payload.question.strip():
        return _bill_upload_error("Please type a question or drop a file first.")
    resp = _execute_founder_assist(payload)
    return JSONResponse(status_code=200, content=resp.model_dump(mode="json"))


@app.post("/api/v1/founder/assist/stream")
def founder_assist_stream_endpoint(payload: FounderAssistRequest):
    """Stream live plain-English process steps via SSE before returning the final FounderAssistResponse."""
    if not payload.question.strip():
        return _bill_upload_error("Please type a question or drop a file first.")

    event_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()

    def _emit(evt: dict[str, Any]) -> None:
        event_queue.put(evt)

    def _worker() -> None:
        try:
            res = _execute_founder_assist(payload, on_progress=_emit)
            event_queue.put({"type": "result", "data": res.model_dump(mode="json")})
        except Exception as exc:
            event_queue.put(
                {
                    "type": "error",
                    "error": f"Request paused safely ({type(exc).__name__}). Please try again.",
                }
            )
        finally:
            event_queue.put(None)

    threading.Thread(target=_worker, daemon=True).start()

    def _iter_sse():
        while True:
            try:
                item = event_queue.get(timeout=15.0)
            except queue.Empty:
                yield ": keepalive\n\n"
                continue
            if item is None:
                break
            yield f"data: {json.dumps(item)}\n\n"

    return StreamingResponse(
        _iter_sse(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


# --- F07 Endpoints: Free Launch Toolkit (Udyam NIC, REG-01 Pre-Flight, Pricing Sim & Trademark) ---


@app.get("/api/v1/launch/catalogs")
def launch_catalogs_endpoint() -> dict[str, Any]:
    """Return curated Udyam NIC 2008 categories and Trademark Nice classes."""
    return get_launch_catalogs()


@app.get("/api/v1/launch/sample-bundle")
def launch_sample_bundle_endpoint() -> dict[str, Any]:
    """Return 1-click realistic launch presets for all 4 Stage 02 Launch Toolkit checks."""
    return {
        "udyam_default": {
            "entity_type": "private_limited",
            "category_key": "apparel",
            "activity_model": "contract_job_work_own_design",
            "plant_machinery_investment_inr": "500000.00",
            "annual_turnover_inr": "3500000.00",
            "plans_trademark_filing": True,
            "planned_tm_classes": 2,
        },
        "reg01_default": {
            "entity_type": "private_limited",
            "brand_state": "MH",
            "premises_type": "rented",
            "pan_number": "AABCL1234C",
            "expected_annual_turnover_inr": "1500000.00",
            "ships_interstate": True,
            "sells_on_marketplace": False,
            "uses_foreign_saas_usd": True,
            "aadhaar_mobile_linked": True,
            "has_pan_and_aadhaar": True,
            "has_entity_constitution_doc": True,
            "has_premises_agreement_or_noc": True,
            "has_owner_utility_or_tax_bill": True,
            "owner_name_matches_utility_bill": True,
            "utility_bill_age_days": 22,
            "has_head_lease_or_operator_noc": False,
            "has_bank_proof_ready": True,
            "has_director_class3_dsc": True,
        },
        "pricing_default": {
            "seller_state": "MH",
            "buyer_state": "KA",
            "skus": [
                {
                    "sku": "LMN-TEE-01",
                    "product_name": "Everyday Organic Tee",
                    "mrp_inclusive": "1499.00",
                    "discount_pct": "10.00",
                    "discount_flat_inr": "0.00",
                    "monthly_units": 200,
                },
                {
                    "sku": "LMN-HDY-02",
                    "product_name": "Dead-Zone Fleece Hoodie",
                    "mrp_inclusive": "2799.00",
                    "discount_pct": "0.00",
                    "discount_flat_inr": "0.00",
                    "monthly_units": 80,
                },
                {
                    "sku": "LMN-JKT-03",
                    "product_name": "Festive Quilted Jacket",
                    "mrp_inclusive": "2999.00",
                    "discount_pct": "15.00",
                    "discount_flat_inr": "0.00",
                    "monthly_units": 100,
                },
            ],
        },
        "trademark_default": {
            "brand_name": "Zarra Studio",
            "category_keys": ["apparel"],
            "include_class_35_retail": True,
            "entity_type": "private_limited",
            "has_udyam_or_dpiit": False,
            "competitor_marks": [],
        },
    }


@app.post("/api/v1/launch/udyam-advisor")
def launch_udyam_advisor_endpoint(payload: UdyamAdvisorRequest) -> JSONResponse:
    return _safe_response(evaluate_udyam_advisor(payload))


@app.post("/api/v1/launch/reg01-preflight")
def launch_reg01_preflight_endpoint(payload: Reg01PreFlightRequest) -> JSONResponse:
    return _safe_response(evaluate_reg01_preflight(payload))


@app.post("/api/v1/launch/pricing-sim")
def launch_pricing_sim_endpoint(payload: LaunchPricingSimRequest) -> JSONResponse:
    return _safe_response(simulate_launch_pricing(payload))


@app.post("/api/v1/launch/trademark-check")
def launch_trademark_check_endpoint(payload: TrademarkPreCheckRequest) -> JSONResponse:
    return _safe_response(check_trademark_precheck(payload))


# --- F08 Endpoints: Two-Way Shopify GraphQL 2026-07+ Compliance Connector ---


@app.get("/api/v1/shopify/sample-catalog")
def shopify_sample_catalog_endpoint() -> dict[str, Any]:
    """Return realistic bundled Shopify Admin GraphQL 2026-07 store catalog JSON."""
    raw = load_sample_shopify_catalog_json()
    parsed = json.loads(raw)
    return {
        "shop_domain": str(parsed.get("shop_domain", "lemon-apparel-studio.myshopify.com")),
        "api_version": str(parsed.get("api_version", "2026-07")),
        "tax_mode": str(parsed.get("tax_mode", "managed_mode")),
        "aato_inr": "15000000.00",
        "catalog_json": raw,
    }


@app.post("/api/v1/shopify/audit")
def shopify_audit_endpoint(payload: ShopifyAuditRequest) -> JSONResponse:
    """Audit Shopify 2026-07+ products for GST 2.0 slabs, Table 12 HSN, and Coupon Cliffs."""
    res = audit_shopify_catalog(payload)
    return _safe_response(res)


@app.post("/api/v1/shopify/apply-diffs")
def shopify_apply_diffs_endpoint(payload: ShopifyApplyDiffsRequest) -> JSONResponse:
    """Apply ONLY founder-approved 2026-07+ Shopify mutations (offline dry-run or live)."""
    audit_req = ShopifyAuditRequest(
        shop_domain=payload.shop_domain,
        api_version=payload.api_version,
        tax_mode=payload.tax_mode,
        aato_inr=payload.aato_inr,
        seller_state=payload.seller_state,
        buyer_state=payload.buyer_state,
        catalog_json=payload.catalog_json,
        collection_registry=payload.collection_registry,
    )
    audit = audit_shopify_catalog(audit_req)
    approved_cards, rejected_records, gate_exceptions = validate_approved_diffs(
        audit,
        payload.approved_diff_ids,
        payload.explicit_founder_approval,
    )
    if gate_exceptions or not approved_cards:
        blocked_res = ShopifyApplyDiffsResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            shop_domain=audit.shop_domain,
            api_version=audit.api_version,
            mode="blocked",
            requested_count=len(payload.approved_diff_ids),
            applied_count=0,
            rejected_count=max(len(rejected_records), len(payload.approved_diff_ids)),
            cost_inr=Decimal("0.00"),
            results=tuple(rejected_records),
            exceptions=tuple(gate_exceptions),
            policy_1_2_1_notice=POLICY_1_2_1_NOTICE,
            plain_english_summary=(
                gate_exceptions[0].narration
                if gate_exceptions
                else "Shopify sync blocked pending explicit founder approval."
            ),
        )
        return _safe_response(blocked_res)

    client = ShopifyGraphQLClient()
    mode, exec_records, exec_exceptions = client.execute_mutations(
        shop_domain=audit.shop_domain,
        api_version=audit.api_version,
        diffs=approved_cards,
        execute_live=payload.execute_live,
    )
    applied_count = sum(1 for r in exec_records if r.status in {"simulated_ok", "applied_live"})
    rejected_count = len(exec_records) - applied_count

    if payload.persist_audit and applied_count > 0:
        mutations_used = sorted({r.mutation_name for r in exec_records if r.status in {"simulated_ok", "applied_live"}})
        get_workspace_store().record_audit_event(
            entity_type="shopify_sync",
            entity_id=audit.shop_domain,
            action="shopify_sync_applied",
            actor="founder",
            detail=(
                f"{mode} applied {applied_count} GraphQL {audit.api_version} change(s) "
                f"({', '.join(mutations_used)}) for {audit.shop_domain}."
            ),
        )

    has_hard = any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exec_exceptions)
    if has_hard or mode == "blocked":
        final_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif exec_exceptions or rejected_count > 0:
        final_state = SafeEndState.NEEDS_REVIEW
    else:
        final_state = SafeEndState.AUTO_VERIFIED

    warnings = tuple(
        ex.narration for ex in exec_exceptions if ex.severity == SafeEndState.NEEDS_REVIEW
    )
    if final_state == SafeEndState.AUTO_VERIFIED:
        summary = (
            f"Safely synced {applied_count} Shopify {audit.api_version} compliance change(s) in "
            f"{mode} mode."
        )
    elif warnings and rejected_count == 0:
        summary = warnings[0]
    else:
        summary = (
            f"Shopify sync finished with {applied_count} applied and {rejected_count} failed/rejected."
        )
    res = ShopifyApplyDiffsResult(
        safe_end_state=final_state,
        shop_domain=audit.shop_domain,
        api_version=audit.api_version,
        mode=mode,
        requested_count=len(approved_cards),
        applied_count=applied_count,
        rejected_count=rejected_count,
        cost_inr=Decimal("0.00"),
        results=tuple(exec_records),
        warnings=warnings,
        exceptions=tuple(exec_exceptions),
        policy_1_2_1_notice=POLICY_1_2_1_NOTICE,
        plain_english_summary=summary,
    )
    return _safe_response(res)


# --- F09 Endpoints: Official GSP API Bridge (GSTR-1/1A/2B/3B, IMS & Rule 26(1)) ---


@app.get("/api/v1/gsp/sample-bundle")
def gsp_sample_bundle_endpoint() -> dict[str, Any]:
    """Return realistic Dec 2026 D2C GSP filing & IMS sample bundle."""
    return load_sample_gsp_bundle()


@app.post("/api/v1/gsp/ims/recompute")
def gsp_ims_recompute_endpoint(payload: IMSRecomputeRequest) -> JSONResponse:
    """Recompute GSTR-2B net ITC from IMS Accept/Reject/Pending/No-Action decisions."""
    return _safe_response(recompute_ims_to_gstr2b(payload))


@app.post("/api/v1/gsp/prepare-returns")
def gsp_prepare_returns_endpoint(payload: GSPFilingPrepareRequest) -> JSONResponse:
    """Prepare GSTR-1, GSTR-1A, IMS->2B & GSTR-3B payloads with Rule 26(1)/88A/88D guards."""
    return _safe_response(prepare_gsp_filing_bundle(payload))


@app.post("/api/v1/gsp/stage-or-file")
def gsp_stage_or_file_endpoint(payload: GSPSubmitRequest) -> JSONResponse:
    """Stage or file ONLY founder-approved returns via official GSP HTTPS API (or Rs 0 Sandbox)."""
    prep_req = GSPFilingPrepareRequest(
        taxpayer_gstin=payload.taxpayer_gstin,
        brand_name=payload.brand_name,
        entity_type=payload.entity_type,
        return_period=payload.return_period,
        as_of_date=payload.as_of_date,
        aato_inr=payload.aato_inr,
        auth_mode=payload.auth_mode,
        gstr1_already_filed=payload.gstr1_already_filed,
        gstr1a_already_filed=payload.gstr1a_already_filed,
        gstr3b_already_filed=payload.gstr3b_already_filed,
        outward_lines=payload.outward_lines,
        late_adjustments=payload.late_adjustments,
        rcm_taxable_value=payload.rcm_taxable_value,
        rcm_igst=payload.rcm_igst,
        ims_records=payload.ims_records,
        claimed_itc_override=payload.claimed_itc_override,
    )
    prep = prepare_gsp_filing_bundle(prep_req)
    gate_blocks = validate_gsp_submission(
        prep, payload.return_type, payload.explicit_founder_approval
    )
    if gate_blocks:
        blocked = GSPSubmitResult(
            safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
            return_type=payload.return_type,
            taxpayer_gstin=prep.taxpayer_gstin,
            return_period=prep.return_period,
            auth_mode=payload.auth_mode,
            mode="blocked",
            cost_inr=Decimal("0.00"),
            exceptions=tuple(gate_blocks),
            plain_english_summary=gate_blocks[0].narration,
        )
        return _safe_response(blocked)

    if payload.return_type == GSPReturnType.IMS_SAVE:
        body_payload: dict[str, Any] = {
            "gstin": prep.taxpayer_gstin,
            "ret_period": prep.return_period,
            "ims_summary": prep.ims_summary.model_dump(mode="json"),
        }
    elif payload.return_type == GSPReturnType.GSTR1:
        body_payload = prep.gstr1_payload
    elif payload.return_type == GSPReturnType.GSTR1A:
        body_payload = prep.gstr1a_payload or {}
    else:
        body_payload = prep.gstr3b_payload

    client = GSPClient()
    mode, host, ref_id, exec_exs = client.submit_return(
        return_type=payload.return_type,
        taxpayer_gstin=prep.taxpayer_gstin,
        return_period=prep.return_period,
        auth_mode=payload.auth_mode,
        payload=body_payload,
        execute_live=payload.execute_live,
    )

    if mode != "blocked" and payload.persist_audit:
        get_workspace_store().record_audit_event(
            entity_type="gsp_filing",
            entity_id=f"{prep.taxpayer_gstin}:{prep.return_period}",
            action="gsp_return_staged",
            actor="founder",
            detail=(
                f"{mode} staged {payload.return_type.value.upper()} ({prep.return_period}) "
                f"via {payload.auth_mode.value} — Ref: {ref_id}."
            ),
        )

    has_hard = any(ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in exec_exs)
    warnings = list(
        ex.narration for ex in exec_exs if ex.severity == SafeEndState.NEEDS_REVIEW
    )
    if (
        payload.return_type == GSPReturnType.IMS_SAVE
        and prep.ims_summary.no_action_risk_count > 0
    ):
        warnings.append(
            f"IMS saved with {prep.ims_summary.no_action_risk_count} unrecognized bill(s) still on 'No Action' "
            "(risk of GSTN auto-accepting on the 14th)."
        )
    if has_hard or mode == "blocked":
        final_state = SafeEndState.HARD_INTEGRITY_BLOCK
        summary = exec_exs[0].narration if exec_exs else "GSP submission blocked."
    elif warnings:
        final_state = SafeEndState.NEEDS_REVIEW
        summary = warnings[0]
    else:
        final_state = SafeEndState.AUTO_VERIFIED
        summary = (
            f"Staged {payload.return_type.value.upper()} for {prep.return_period} safely in "
            f"{mode} ({host}). Reference: {ref_id}."
        )

    res = GSPSubmitResult(
        safe_end_state=final_state,
        return_type=payload.return_type,
        taxpayer_gstin=prep.taxpayer_gstin,
        return_period=prep.return_period,
        auth_mode=payload.auth_mode,
        mode=mode,
        arn_or_reference_id=ref_id,
        gsp_provider_host=host,
        cost_inr=Decimal("0.00"),
        warnings=tuple(warnings),
        exceptions=tuple(exec_exs),
        payload_preview=body_payload,
        plain_english_summary=summary,
    )
    return _safe_response(res)


# --- Filing Compiler & Opening Electronic Credit Ledger Endpoints (P0-01 / P0-02 / P0-03) ---


def _filing_q(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@app.get("/api/v1/filing/credit-ledger/{return_period}")
def get_filing_credit_ledger_endpoint(
    return_period: str,
    company_id: str | None = None,
) -> JSONResponse:
    """Return saved opening Electronic Credit Ledger balances for a GST return period."""
    store = get_workspace_store()
    try:
        rec = store.get_opening_credit_ledger(return_period, company_id=company_id)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    return JSONResponse(status_code=200, content=rec.model_dump(mode="json"))


@app.put("/api/v1/filing/credit-ledger/{return_period}")
def put_filing_credit_ledger_endpoint(
    return_period: str,
    payload: OpeningCreditLedgerUpdateRequest,
) -> JSONResponse:
    """Persist opening Electronic Credit Ledger IGST/CGST/SGST balances for a return period."""
    store = get_workspace_store()
    try:
        rec = store.save_opening_credit_ledger(
            return_period,
            opening_itc_igst=payload.opening_itc_igst,
            opening_itc_cgst=payload.opening_itc_cgst,
            opening_itc_sgst=payload.opening_itc_sgst,
            company_id=payload.company_id,
            actor="founder",
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    return JSONResponse(status_code=200, content=rec.model_dump(mode="json"))


def _compile_period_filing_context(
    store: WorkspaceStore,
    return_period: str,
    request: UnifiedFilingPrepareRequest,
) -> dict[str, Any]:
    """Compile official GSTN GSTR-1/3B JSONs, GSTR-2B replay & opening credit ledger for a period."""
    z = Decimal("0.00")
    period = normalize_return_period(return_period)
    if not period:
        raise ValueError("return_period must be MMYYYY (e.g. '122026').")
    profile = store.get_brand_profile(company_id=request.company_id)
    cid = profile.brand_id
    as_of_date = request.as_of_date or date.today()
    compile_exceptions: list[ReconciliationException] = []
    compile_warnings: list[str] = []

    sales_run = store.get_latest_sales_summary(return_period=period, company_id=cid)
    bills = store.get_period_stored_bills(return_period=period, company_id=cid)
    has_sales_data = sales_run is not None
    sales_run_id = ""
    g2b_run_id = ""
    rcm_bills_count = sum(1 for b in bills if b.result.is_rcm)
    outward_lines: list[GSPOutwardSupplyLine] = []
    converted_cn_count = 0
    sales_summary_out = None
    sales_recon_date_out = None

    if sales_run is not None:
        summary, recon_date, _run_id = sales_run
        sales_summary_out = summary
        sales_recon_date_out = recon_date
        sales_run_id = _run_id
        for ex in summary.exceptions:
            if ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK:
                compile_exceptions.append(ex)
        outward_lines.extend(summary.outward_lines)
        for cn in summary.credit_notes:
            state_code = normalize_state_code(cn.buyer_state)
            if state_code not in STATE_CODE_TO_GST_PREFIX:
                continue
            outward_lines.append(
                GSPOutwardSupplyLine(
                    doc_no=cn.credit_note_no,
                    doc_date=cn.credit_note_date,
                    supply_kind="cdnr_credit_note",
                    recipient_gstin=cn.buyer_gstin.strip().upper(),
                    place_of_supply=STATE_CODE_TO_GST_PREFIX.get(state_code, "27"),
                    hsn_code=cn.hsn_code,
                    uqc=cn.uqc or "PCS",
                    quantity=cn.quantity,
                    taxable_value=cn.taxable_value,
                    cgst=cn.cgst,
                    sgst=cn.sgst,
                    igst=cn.igst,
                    cess=z,
                    reverse_charge=False,
                    inv_typ="R",
                    orig_doc_no=cn.original_order_id,
                    cdnur_typ="",
                )
            )
            converted_cn_count += 1

        if not summary.outward_lines:
            out_cgst_leg = z
            out_sgst_leg = z
            out_igst_leg = z
            sales_rev_leg = z
            sales_ret_leg = z
            for posting in summary.trial_balance:
                if posting.account == "Output_CGST":
                    out_cgst_leg = _filing_q(out_cgst_leg + max(z, posting.cr - posting.dr))
                elif posting.account == "Output_SGST":
                    out_sgst_leg = _filing_q(out_sgst_leg + max(z, posting.cr - posting.dr))
                elif posting.account == "Output_IGST":
                    out_igst_leg = _filing_q(out_igst_leg + max(z, posting.cr - posting.dr))
                elif posting.account == "Sales_Revenue":
                    sales_rev_leg = _filing_q(sales_rev_leg + max(z, posting.cr - posting.dr))
                elif posting.account == "Sales_Returns_RTO":
                    sales_ret_leg = _filing_q(sales_ret_leg + max(z, posting.dr - posting.cr))
            if out_cgst_leg > z or out_sgst_leg > z or out_igst_leg > z:
                taxable_leg = max(z, _filing_q(sales_rev_leg - sales_ret_leg))
                seller_code = normalize_state_code(profile.brand_state)
                seller_pos = STATE_CODE_TO_GST_PREFIX.get(
                    seller_code, profile.brand_gstin.strip().upper()[:2] or "27"
                )
                inter_pos = "29" if seller_pos != "29" else "27"
                intra_tax_leg = _filing_q(out_cgst_leg + out_sgst_leg)
                inter_tax_leg = _filing_q(out_igst_leg)
                if intra_tax_leg > z and inter_tax_leg > z:
                    total_leg_tax = _filing_q(intra_tax_leg + inter_tax_leg)
                    intra_taxable_leg = (
                        _filing_q(taxable_leg * intra_tax_leg / total_leg_tax)
                        if total_leg_tax > z
                        else z
                    )
                    if intra_taxable_leg < z:
                        intra_taxable_leg = z
                    if intra_taxable_leg > taxable_leg:
                        intra_taxable_leg = taxable_leg
                    inter_taxable_leg = _filing_q(taxable_leg - intra_taxable_leg)
                    outward_lines.append(
                        GSPOutwardSupplyLine(
                            doc_no=f"LEGACY-{period}-INTRA",
                            doc_date=recon_date,
                            supply_kind="b2c",
                            recipient_gstin="",
                            place_of_supply=seller_pos,
                            hsn_code="",
                            uqc="PCS",
                            quantity=Decimal("1"),
                            taxable_value=intra_taxable_leg,
                            cgst=out_cgst_leg,
                            sgst=out_sgst_leg,
                            igst=z,
                            cess=z,
                        )
                    )
                    outward_lines.append(
                        GSPOutwardSupplyLine(
                            doc_no=f"LEGACY-{period}-INTER",
                            doc_date=recon_date,
                            supply_kind="b2c",
                            recipient_gstin="",
                            place_of_supply=inter_pos,
                            hsn_code="",
                            uqc="PCS",
                            quantity=Decimal("1"),
                            taxable_value=inter_taxable_leg,
                            cgst=z,
                            sgst=z,
                            igst=out_igst_leg,
                            cess=z,
                        )
                    )
                elif intra_tax_leg > z:
                    outward_lines.append(
                        GSPOutwardSupplyLine(
                            doc_no=f"LEGACY-{period}",
                            doc_date=recon_date,
                            supply_kind="b2c",
                            recipient_gstin="",
                            place_of_supply=seller_pos,
                            hsn_code="",
                            uqc="PCS",
                            quantity=Decimal("1"),
                            taxable_value=taxable_leg,
                            cgst=out_cgst_leg,
                            sgst=out_sgst_leg,
                            igst=z,
                            cess=z,
                        )
                    )
                else:
                    outward_lines.append(
                        GSPOutwardSupplyLine(
                            doc_no=f"LEGACY-{period}",
                            doc_date=recon_date,
                            supply_kind="b2c",
                            recipient_gstin="",
                            place_of_supply=inter_pos,
                            hsn_code="",
                            uqc="PCS",
                            quantity=Decimal("1"),
                            taxable_value=taxable_leg,
                            cgst=z,
                            sgst=z,
                            igst=out_igst_leg,
                            cess=z,
                        )
                    )
                leg_tax = _filing_q(out_cgst_leg + out_sgst_leg + out_igst_leg)
                compile_exceptions.append(
                    ReconciliationException(
                        source="filing_compiler",
                        code="LEGACY_SALES_SUMMARY_AGGREGATED",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=leg_tax,
                        narration=(
                            "Legacy saved sales summary has no per-invoice outward lines; "
                            f"reconstructed an aggregated B2C line for Rs {leg_tax} output GST "
                            "from the trial balance. Re-run sales reconciliation for invoice-level GSTR-1."
                        ),
                        metadata={"return_period": period},
                    )
                )
    else:
        compile_warnings.append(
            f"No saved sales reconciliation run found for {period}."
        )
        if bills:
            if any(
                b.result.posted_to_ledger
                and b.result.safe_end_state == SafeEndState.AUTO_VERIFIED
                and (b.result.eligible_goods_itc + b.result.eligible_services_itc) > z
                for b in bills
            ):
                compile_exceptions.append(
                    ReconciliationException(
                        source="filing_compiler",
                        code="MISSING_SALES_RUN_FOR_PERIOD",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=z,
                        narration=(
                            f"Purchase bills exist in {period} but no sales reconciliation run was "
                            "saved for this period. Reconcile Shopify sales before filing."
                        ),
                        metadata={"return_period": period},
                    )
                )

    rcm_taxable = z
    rcm_igst_req = z
    rcm_cgst_req = z
    rcm_sgst_req = z
    booked_domestic_rcm_i = z
    booked_domestic_rcm_c = z
    booked_domestic_rcm_s = z
    posted_domestic_itc = z
    for stored_bill in bills:
        res = stored_bill.result
        if not res.posted_to_ledger or res.safe_end_state != SafeEndState.AUTO_VERIFIED:
            continue
        if res.is_rcm:
            rcm_taxable = _filing_q(rcm_taxable + res.taxable_value)
            rcm_igst_req = _filing_q(rcm_igst_req + res.rcm_igst_payable)
            if res.vendor_gstin.strip():
                booked_domestic_rcm_i = _filing_q(
                    booked_domestic_rcm_i + res.rcm_igst_payable
                )
        else:
            posted_domestic_itc = _filing_q(
                posted_domestic_itc + res.eligible_goods_itc + res.eligible_services_itc
            )

    direct_itc_i = z
    direct_itc_c = z
    direct_itc_s = z
    direct_rev_i = z
    direct_rev_c = z
    direct_rev_s = z
    direct_inelig_i = z
    direct_inelig_c = z
    direct_inelig_s = z
    import_itc_i = z
    import_itc_cess = z
    isd_itc_i = z
    isd_itc_c = z
    isd_itc_s = z

    replayed_gstr2b_recon = None
    gstr2b_replay_failed = False
    if request.ims_records is None:
        g2b_run = store.get_latest_gstr2b_run(return_period=period, company_id=cid)
        if g2b_run is None:
            if posted_domestic_itc > z:
                compile_exceptions.append(
                    ReconciliationException(
                        source="filing_compiler",
                        code="GSTR2B_NOT_AVAILABLE_FAIL_CLOSED",
                        severity=SafeEndState.NEEDS_REVIEW,
                        bucket=TriageBucket.C,
                        amount_diff=posted_domestic_itc,
                        narration=(
                            f"No GSTR-2B run exists for {period}; claiming Rs 0.00 GSTR-2B ITC "
                            "under Rule 36(4) fail-closed until GSTR-2B is uploaded and reconciled."
                        ),
                        metadata={"return_period": period},
                    )
                )
        else:
            _stored_recon, raw_gstr2b, _g2b_run_id = g2b_run
            g2b_run_id = _g2b_run_id
            try:
                g2b_doc = parse_gstr2b_json(raw_gstr2b)
                period_bill_ids = {b.bill_id for b in bills}
                cf_ids = set(request.carry_forward_bill_ids)
                all_drafts = store.get_saved_drafts(company_id=cid)
                selected_drafts = [
                    d
                    for d in all_drafts
                    if d.bill_id in period_bill_ids or d.bill_id in cf_ids
                ]
                recon = reconcile_gstr2b(
                    g2b_doc,
                    selected_drafts,
                    brand_state=profile.brand_state,
                    brand_gstin=profile.brand_gstin,
                    booking_date=as_of_date,
                    carry_forward_bill_ids=cf_ids,
                    scope_to_return_period=True,
                )
            except Exception as exc:  # fail-closed on corrupt saved JSON
                compile_exceptions.append(
                    ReconciliationException(
                        source="filing_compiler",
                        code="GSTR2B_REPLAY_FAILED",
                        severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                        bucket=TriageBucket.A,
                        amount_diff=z,
                        narration=f"Saved GSTR-2B JSON for {period} could not be replayed: {exc}",
                    )
                )
                recon = None
                gstr2b_replay_failed = True
            if recon is not None:
                replayed_gstr2b_recon = recon
                for ex in recon.exceptions:
                    if ex.severity in {
                        SafeEndState.HARD_INTEGRITY_BLOCK,
                        SafeEndState.NEEDS_REVIEW,
                    }:
                        compile_exceptions.append(ex)
                heads = recon.gstr3b_table_heads
                h_4a1 = heads.get("4(A)(1)")
                if h_4a1 is not None:
                    import_itc_i = _filing_q(h_4a1.igst)
                    import_itc_cess = _filing_q(h_4a1.cess)
                h_4a4 = heads.get("4(A)(4)")
                if h_4a4 is not None:
                    isd_itc_i = _filing_q(h_4a4.igst)
                    isd_itc_c = _filing_q(h_4a4.cgst)
                    isd_itc_s = _filing_q(h_4a4.sgst)
                h_4a5 = heads.get("4(A)(5)")
                if h_4a5 is not None:
                    direct_itc_i = _filing_q(h_4a5.igst)
                    direct_itc_c = _filing_q(h_4a5.cgst)
                    direct_itc_s = _filing_q(h_4a5.sgst)
                h_4b = heads.get("4(B)")
                if h_4b is not None:
                    direct_rev_i = _filing_q(h_4b.igst)
                    direct_rev_c = _filing_q(h_4b.cgst)
                    direct_rev_s = _filing_q(h_4b.sgst)
                h_4d1 = heads.get("4(D)(1)")
                if h_4d1 is not None:
                    direct_inelig_i = _filing_q(h_4d1.igst)
                    direct_inelig_c = _filing_q(h_4d1.cgst)
                    direct_inelig_s = _filing_q(h_4d1.sgst)
                extra_rcm_i = z
                extra_rcm_c = z
                extra_rcm_s = z
                h_4a3 = heads.get("4(A)(3)")
                if h_4a3 is not None:
                    extra_rcm_i = max(z, _filing_q(h_4a3.igst - rcm_igst_req))
                    extra_rcm_c = max(z, _filing_q(h_4a3.cgst))
                    extra_rcm_s = max(z, _filing_q(h_4a3.sgst))
                g2b_rev_invoices = [
                    inv
                    for inv in g2b_doc.invoices
                    if inv.reverse_charge and inv.itc_available
                ]
                rev_y_i = _filing_q(
                    sum((_filing_q(inv.igst) for inv in g2b_rev_invoices), z)
                )
                rev_y_c = _filing_q(
                    sum((_filing_q(inv.cgst) for inv in g2b_rev_invoices), z)
                )
                rev_y_s = _filing_q(
                    sum((_filing_q(inv.sgst) for inv in g2b_rev_invoices), z)
                )
                extra_rcm_i = max(
                    extra_rcm_i,
                    max(z, _filing_q(rev_y_i - booked_domestic_rcm_i)),
                )
                extra_rcm_c = max(
                    extra_rcm_c,
                    max(z, _filing_q(rev_y_c - booked_domestic_rcm_c)),
                )
                extra_rcm_s = max(
                    extra_rcm_s,
                    max(z, _filing_q(rev_y_s - booked_domestic_rcm_s)),
                )
                if extra_rcm_i > z or extra_rcm_c > z or extra_rcm_s > z:
                    rcm_igst_req = _filing_q(rcm_igst_req + extra_rcm_i)
                    rcm_cgst_req = _filing_q(rcm_cgst_req + extra_rcm_c)
                    rcm_sgst_req = _filing_q(rcm_sgst_req + extra_rcm_s)
                    g2b_rcm_taxable_sum = _filing_q(
                        sum(
                            (_filing_q(inv.taxable_value) for inv in g2b_rev_invoices),
                            z,
                        )
                    )
                    already_counted_book_rcm_taxable = _filing_q(
                        sum(
                            (
                                _filing_q(item.books_taxable)
                                for item in recon.items
                                if item.gstr3b_table == "4(A)(3)"
                                and item.status == GSTR2BMatchStatus.RCM_SELF_ASSESSED
                                and item.supplier_gstin != "FOREIGN_SAAS"
                                and item.books_taxable > z
                            ),
                            z,
                        )
                    )
                    if g2b_rcm_taxable_sum > z:
                        extra_rcm_taxable = max(
                            z,
                            _filing_q(g2b_rcm_taxable_sum - already_counted_book_rcm_taxable),
                        )
                    else:
                        fallback_taxable = _filing_q(
                            sum(
                                (
                                    _filing_q(item.gstr2b_taxable)
                                    for item in recon.items
                                    if item.gstr3b_table == "4(A)(3)"
                                ),
                                z,
                            )
                        )
                        extra_rcm_taxable = max(
                            z,
                            _filing_q(fallback_taxable - already_counted_book_rcm_taxable),
                        )
                    if extra_rcm_taxable > z:
                        rcm_taxable = _filing_q(rcm_taxable + extra_rcm_taxable)
                    else:
                        compile_exceptions.append(
                            ReconciliationException(
                                source="filing_compiler",
                                code="RCM_TAXABLE_VALUE_MISSING",
                                severity=SafeEndState.NEEDS_REVIEW,
                                bucket=TriageBucket.C,
                                amount_diff=_filing_q(
                                    extra_rcm_i + extra_rcm_c + extra_rcm_s
                                ),
                                narration=(
                                    "GSTR-2B reverse-charge tax was found but the real taxable "
                                    "value could not be derived; review RCM Table 3.1(d) before filing."
                                ),
                                metadata={"return_period": period},
                            )
                        )

    stored_opening = store.get_opening_credit_ledger(period, company_id=cid)
    eff_open_i = (
        request.opening_itc_igst
        if request.opening_itc_igst is not None
        else stored_opening.opening_itc_igst
    )
    eff_open_c = (
        request.opening_itc_cgst
        if request.opening_itc_cgst is not None
        else stored_opening.opening_itc_cgst
    )
    eff_open_s = (
        request.opening_itc_sgst
        if request.opening_itc_sgst is not None
        else stored_opening.opening_itc_sgst
    )
    if request.persist_opening_itc:
        try:
            store.save_opening_credit_ledger(
                period,
                opening_itc_igst=eff_open_i,
                opening_itc_cgst=eff_open_c,
                opening_itc_sgst=eff_open_s,
                company_id=cid,
                actor="founder",
            )
        except ValueError as exc:
            compile_exceptions.append(
                ReconciliationException(
                    source="filing_compiler",
                    code="INVALID_OPENING_CREDIT_LEDGER",
                    severity=SafeEndState.HARD_INTEGRITY_BLOCK,
                    bucket=TriageBucket.A,
                    amount_diff=z,
                    narration=f"Could not persist opening Electronic Credit Ledger: {exc}",
                )
            )

    if request.auth_mode is not None:
        auth_mode = request.auth_mode
    elif profile.entity_type in {
        EntityType.PRIVATE_LIMITED,
        EntityType.LLP,
        EntityType.OPC,
    }:
        auth_mode = GSPAuthMode.DSC_CLASS3
    else:
        auth_mode = GSPAuthMode.EVC_OTP

    prep_request = GSPFilingPrepareRequest(
        taxpayer_gstin=profile.brand_gstin,
        brand_name=profile.brand_name,
        entity_type=profile.entity_type,
        return_period=period,
        as_of_date=as_of_date,
        aato_inr=profile.prior_fy_turnover_inr,
        auth_mode=auth_mode,
        gstr1_already_filed=request.gstr1_already_filed,
        gstr1a_already_filed=request.gstr1a_already_filed,
        gstr3b_already_filed=request.gstr3b_already_filed,
        outward_lines=outward_lines,
        late_adjustments=request.late_adjustments,
        rcm_taxable_value=rcm_taxable,
        rcm_igst=rcm_igst_req,
        rcm_cgst=rcm_cgst_req,
        rcm_sgst=rcm_sgst_req,
        opening_itc_igst=_filing_q(eff_open_i),
        opening_itc_cgst=_filing_q(eff_open_c),
        opening_itc_sgst=_filing_q(eff_open_s),
        import_goods_itc_igst=import_itc_i,
        import_goods_itc_cess=import_itc_cess,
        isd_itc_igst=isd_itc_i,
        isd_itc_cgst=isd_itc_c,
        isd_itc_sgst=isd_itc_s,
        direct_gstr2b_itc_igst=direct_itc_i,
        direct_gstr2b_itc_cgst=direct_itc_c,
        direct_gstr2b_itc_sgst=direct_itc_s,
        direct_gstr2b_rev_igst=direct_rev_i,
        direct_gstr2b_rev_cgst=direct_rev_c,
        direct_gstr2b_rev_sgst=direct_rev_s,
        direct_gstr2b_inelig_igst=direct_inelig_i,
        direct_gstr2b_inelig_cgst=direct_inelig_c,
        direct_gstr2b_inelig_sgst=direct_inelig_s,
        ims_records=request.ims_records or [],
        claimed_itc_override=request.claimed_itc_override,
    )
    prep = prepare_gsp_filing_bundle(prep_request)

    gstr1_errors = validate_gstn_gstr1_payload(prep.gstr1_payload)
    gstr3b_errors = validate_gstn_gstr3b_payload(prep.gstr3b_payload)
    gstr1_valid = len(gstr1_errors) == 0
    gstr3b_valid = len(gstr3b_errors) == 0
    gstr1_offline_text = dumps_gstn_gstr1_json(prep.gstr1_payload)
    gstr3b_offline_text = dumps_gstn_gstr3b_json(prep.gstr3b_payload)

    all_exceptions = list(prep.exceptions) + compile_exceptions
    has_hard = (
        prep.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK
        or any(e.severity == SafeEndState.HARD_INTEGRITY_BLOCK for e in compile_exceptions)
        or not gstr1_valid
        or not gstr3b_valid
    )
    has_review = (
        prep.safe_end_state == SafeEndState.NEEDS_REVIEW
        or any(e.severity == SafeEndState.NEEDS_REVIEW for e in compile_exceptions)
    )
    if has_hard:
        final_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif has_review:
        final_state = SafeEndState.NEEDS_REVIEW
    else:
        final_state = SafeEndState.AUTO_VERIFIED

    schema_validation = {
        "gstr1_valid": gstr1_valid,
        "gstr3b_valid": gstr3b_valid,
        "gstr1_errors": gstr1_errors,
        "gstr3b_errors": gstr3b_errors,
    }
    return {
        "company_id": cid,
        "period": period,
        "profile": profile,
        "as_of_date": as_of_date,
        "prep": prep,
        "gstr1_offline_text": gstr1_offline_text,
        "gstr3b_offline_text": gstr3b_offline_text,
        "gstr1_errors": gstr1_errors,
        "gstr3b_errors": gstr3b_errors,
        "gstr1_valid": gstr1_valid,
        "gstr3b_valid": gstr3b_valid,
        "opening_credit_ledger": {
            "igst": _filing_q(eff_open_i),
            "cgst": _filing_q(eff_open_c),
            "sgst": _filing_q(eff_open_s),
        },
        "eff_open_i": eff_open_i,
        "eff_open_c": eff_open_c,
        "eff_open_s": eff_open_s,
        "compile_warnings": compile_warnings,
        "compile_exceptions": compile_exceptions,
        "final_state": final_state,
        "replayed_gstr2b_recon": replayed_gstr2b_recon,
        "gstr2b_replay_failed": gstr2b_replay_failed,
        "sales_summary": sales_summary_out,
        "sales_recon_date": sales_recon_date_out,
        "sales_run_id": sales_run_id,
        "period_bills": bills,
        "g2b_run_id": g2b_run_id,
        "rcm_bills_count": rcm_bills_count,
        "has_sales_data": has_sales_data,
        "outward_lines": outward_lines,
        "converted_cn_count": converted_cn_count,
        "rcm_taxable": rcm_taxable,
        "rcm_igst_req": rcm_igst_req,
        "rcm_cgst_req": rcm_cgst_req,
        "rcm_sgst_req": rcm_sgst_req,
        "all_exceptions": all_exceptions,
        "schema_validation": schema_validation,
    }


@app.post("/api/v1/filing/prepare/{return_period}")
def prepare_unified_filing_endpoint(
    return_period: str,
    payload: UnifiedFilingPrepareRequest | None = None,
) -> JSONResponse:
    """Compile official GSTN GSTR-1 & GSTR-3B JSONs directly from SQLite books for a period."""
    store = get_workspace_store()
    request = payload or UnifiedFilingPrepareRequest()
    try:
        ctx = _compile_period_filing_context(store, return_period, request)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    cid = ctx["company_id"]
    period = ctx["period"]
    profile = ctx["profile"]
    prep = ctx["prep"]
    final_state = ctx["final_state"]
    prep_dump = prep.model_dump(mode="json")
    response_body: dict[str, Any] = {
        "status": (
            "auto_verified"
            if final_state == SafeEndState.AUTO_VERIFIED
            else "review_draft"
        ),
        "safe_end_state": final_state.value,
        "company_id": cid,
        "return_period": period,
        "taxpayer_gstin": profile.brand_gstin,
        "brand_name": profile.brand_name,
        "plain_english_summary": prep.plain_english_summary,
        "compiled_sources": {
            "sales_run_id": ctx["sales_run_id"],
            "gstr2b_run_id": ctx["g2b_run_id"],
            "purchase_bills_count": len(ctx["period_bills"]),
            "rcm_bills_count": ctx["rcm_bills_count"],
        },
        "has_sales_data": ctx["has_sales_data"],
        "outward_lines_count": len(ctx["outward_lines"]),
        "credit_notes_count": ctx["converted_cn_count"],
        "rcm_taxable_value": str(ctx["rcm_taxable"]),
        "rcm_igst": str(ctx["rcm_igst_req"]),
        "rcm_cgst": str(ctx["rcm_cgst_req"]),
        "rcm_sgst": str(ctx["rcm_sgst_req"]),
        "opening_credit_ledger": {
            "igst": str(_filing_q(ctx["eff_open_i"])),
            "cgst": str(_filing_q(ctx["eff_open_c"])),
            "sgst": str(_filing_q(ctx["eff_open_s"])),
        },
        "gstr1_payload": prep.gstr1_payload,
        "gstr3b_payload": prep.gstr3b_payload,
        "gstr1_json": prep.gstr1_payload,
        "gstr3b_json": prep.gstr3b_payload,
        "gstr1_offline_json_text": ctx["gstr1_offline_text"],
        "gstr3b_offline_json_text": ctx["gstr3b_offline_text"],
        "schema_validation": ctx["schema_validation"],
        "gstr1_valid": ctx["gstr1_valid"],
        "gstr3b_valid": ctx["gstr3b_valid"],
        "result": prep_dump,
        "warnings": list(prep.warnings) + list(ctx["compile_warnings"]),
        "exceptions": [e.model_dump(mode="json") for e in ctx["all_exceptions"]],
    }
    if final_state == SafeEndState.AUTO_VERIFIED and ctx["gstr1_valid"] and ctx["gstr3b_valid"]:
        return JSONResponse(status_code=200, content=response_body)
    return JSONResponse(status_code=422, content=response_body)


# --- Sprint B2 Endpoints: 1-Click Complete CA Audit Pack (.zip) ---


def _audit_pack_blocked_response(code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
            "code": code,
            "error": message,
        },
    )


def _safe_audit_pack_header_filename(raw: str) -> str:
    base = (raw or "").replace("\\", "/").split("/")[-1]
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", base).strip("._-")
    if not cleaned:
        cleaned = "lemon_ca_audit_pack"
    if not cleaned.lower().endswith(".zip"):
        cleaned = f"{cleaned}.zip"
    return cleaned


def _execute_ca_audit_pack_export(
    store: WorkspaceStore,
    return_period: str,
    req: CAAuditPackRequest,
    *,
    output_format: str = "zip",
) -> Response:
    fmt = (output_format or "").strip().lower()
    if fmt not in {"zip", "json"}:
        return _audit_pack_blocked_response(
            "INVALID_OUTPUT_FORMAT",
            f"Unsupported CA Audit Pack format '{output_format}'. Use 'zip' or 'json'.",
        )

    prep_req = UnifiedFilingPrepareRequest(
        company_id=req.company_id,
        as_of_date=req.as_of_date,
        opening_itc_igst=req.opening_itc_igst,
        opening_itc_cgst=req.opening_itc_cgst,
        opening_itc_sgst=req.opening_itc_sgst,
        persist_opening_itc=False,
        carry_forward_bill_ids=list(req.carry_forward_bill_ids),
    )
    try:
        ctx = _compile_period_filing_context(store, return_period, prep_req)
    except ValueError as exc:
        return _audit_pack_blocked_response("INVALID_AUDIT_PACK_REQUEST", str(exc))

    if ctx["gstr2b_replay_failed"]:
        return _audit_pack_blocked_response(
            "GSTR2B_REPLAY_FAILED",
            f"Saved GSTR-2B JSON for {ctx['period']} could not be replayed; fix or re-upload GSTR-2B before export.",
        )

    cid = ctx["company_id"]
    period = ctx["period"]
    profile = ctx["profile"]
    period_bills = ctx["period_bills"]

    purchase_batch = reconcile_purchase_bill_batch(
        [b.draft for b in period_bills],
        brand_state=profile.brand_state,
        brand_gstin=profile.brand_gstin,
        booking_date=None,
    )
    if purchase_batch.hard_blocked_count > 0:
        hard_note = next(
            (
                ex.narration
                for ex in purchase_batch.exceptions
                if ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK
            ),
            "One or more period purchase bills have a hard integrity block.",
        )
        return _audit_pack_blocked_response("PURCHASE_BILL_HARD_BLOCK", hard_note)

    period_start_date = date(int(period[2:]), int(period[:2]), 1)
    fy = indian_fy_for_date(period_start_date)
    quarter = indian_quarter_for_date(period_start_date)
    tds_quarter_entries = store.list_tds_entries(company_id=cid, financial_year=fy, quarter=quarter)
    tds_period_entries = store.list_tds_entries(company_id=cid, return_period=period)

    original_bill_files: list[tuple[str, str, str, bytes]] = []
    for b in period_bills:
        doc = store.get_bill_document(b.bill_id, company_id=cid)
        if doc is not None and len(doc[2]) > 0:
            original_bill_files.append((b.bill_id, doc[0], doc[1], doc[2]))

    try:
        zip_bytes, meta = build_complete_ca_audit_pack_zip(
            company_id=cid,
            profile=profile,
            return_period=period,
            as_of_date=ctx["as_of_date"],
            prep=ctx["prep"],
            gstr1_offline_text=ctx["gstr1_offline_text"],
            gstr3b_offline_text=ctx["gstr3b_offline_text"],
            gstr1_errors=ctx["gstr1_errors"],
            gstr3b_errors=ctx["gstr3b_errors"],
            sales_summary=ctx["sales_summary"],
            sales_recon_date=ctx["sales_recon_date"],
            sales_run_id=ctx["sales_run_id"],
            period_bills=period_bills,
            gstr2b_recon=ctx["replayed_gstr2b_recon"],
            purchase_batch=purchase_batch,
            tds_quarter_entries=tds_quarter_entries,
            tds_period_entries=tds_period_entries,
            original_bill_files=original_bill_files,
            opening_credit_ledger=ctx["opening_credit_ledger"],
            compile_warnings=ctx["compile_warnings"],
            compile_exceptions=ctx["compile_exceptions"],
            final_state=ctx["final_state"],
            require_auto_verified=req.require_auto_verified,
            practitioner_name=req.practitioner_name,
        )
    except CAAuditPackError as exc:
        return _audit_pack_blocked_response(exc.code, exc.message)

    if req.persist_audit:
        store.record_audit_event(
            entity_type="ca_audit_pack",
            entity_id=f"{cid}:{period}",
            action="ca_audit_pack_exported",
            actor="founder",
            detail=(
                f"Exported Complete CA Audit Pack ZIP '{meta.filename}' "
                f"({meta.files_count} files, {meta.original_bills_attached_count} original bills, "
                f"SHA-256: {meta.zip_sha256[:16]}...)"
            ),
            company_id=cid,
        )

    if fmt == "json":
        return JSONResponse(
            status_code=200,
            content={
                **meta.model_dump(mode="json"),
                "zip_base64": base64.b64encode(zip_bytes).decode("ascii"),
            },
        )

    safe_fn = _safe_audit_pack_header_filename(meta.filename)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{safe_fn}"',
            "X-Lemon-Audit-Pack-SHA256": meta.zip_sha256,
            "X-Lemon-Audit-Pack-Files": str(meta.files_count),
            "X-Lemon-Safe-End-State": meta.safe_end_state.value,
            "X-Lemon-Filing-Ready": "true" if meta.filing_ready else "false",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/v1/export/ca-audit-pack/{return_period}")
def export_ca_audit_pack_get_endpoint(
    return_period: str,
    company_id: str | None = None,
    as_of_date: date | None = None,
    format: str = "zip",
    require_auto_verified: bool = False,
    persist_audit: bool = True,
    practitioner_name: str = "",
) -> Response:
    """Download the 1-click SHA-256-verified Complete CA Audit Pack (.zip) for a return period."""
    req = CAAuditPackRequest(
        company_id=company_id,
        as_of_date=as_of_date,
        require_auto_verified=require_auto_verified,
        persist_audit=persist_audit,
        practitioner_name=practitioner_name[:200],
    )
    return _execute_ca_audit_pack_export(
        get_workspace_store(),
        return_period,
        req,
        output_format=format,
    )


@app.post("/api/v1/export/ca-audit-pack/{return_period}")
def export_ca_audit_pack_post_endpoint(
    return_period: str,
    payload: CAAuditPackRequest | None = None,
    format: str = "zip",
) -> Response:
    """Build the 1-click Complete CA Audit Pack with optional POST overrides."""
    req = payload or CAAuditPackRequest()
    return _execute_ca_audit_pack_export(
        get_workspace_store(),
        return_period,
        req,
        output_format=format,
    )


# --- F10 Endpoints: Compliance Calendar, Regulatory Alerts & Honest Govt Schemes ---


def _hydrate_compliance_profile(payload: ComplianceProfileRequest) -> ComplianceProfileRequest:
    if payload.use_workspace_books and payload.workspace_signals is None:
        ws = get_workspace_store().get_workspace_state()
        return payload.model_copy(update={"workspace_signals": extract_workspace_signals(ws)})
    return payload


@app.get("/api/v1/compliance/sample-profile")
def compliance_sample_profile_endpoint() -> dict[str, Any]:
    """Return 1-click brand compliance presets for Calendar, Alerts & Honest Govt Schemes."""
    return load_sample_compliance_profile()


@app.post("/api/v1/compliance/calendar")
def compliance_calendar_endpoint(payload: ComplianceProfileRequest) -> JSONResponse:
    """Compute entity-, state-, and QRMP-aware upcoming Indian statutory deadlines."""
    return _safe_response(build_compliance_calendar(_hydrate_compliance_profile(payload)))


@app.post("/api/v1/compliance/alerts")
def compliance_alerts_endpoint(payload: ComplianceProfileRequest) -> JSONResponse:
    """Return ledger-triggered 2025-2026 Indian D2C regulatory alerts."""
    return _safe_response(evaluate_regulatory_alerts(_hydrate_compliance_profile(payload)))


@app.post("/api/v1/compliance/schemes")
def compliance_schemes_endpoint(payload: ComplianceProfileRequest) -> JSONResponse:
    """Evaluate honest Indian government schemes eligibility without false promises."""
    return _safe_response(evaluate_govt_schemes(payload))


@app.post("/api/v1/compliance/overview")
def compliance_overview_endpoint(payload: ComplianceProfileRequest) -> JSONResponse:
    """Run Calendar, Regulatory Alerts & Honest Govt Schemes together (with optional SQLite sync)."""
    ws = get_workspace_store().get_workspace_state() if payload.use_workspace_books else None
    return _safe_response(build_compliance_overview(payload, workspace_state=ws))


# --- F11 Endpoints: Connected Banking Recon & Salaried 2-GSTP Pod Workbench ---


@app.get("/api/v1/banking/sample-bundle")
def banking_sample_bundle_endpoint() -> dict[str, Any]:
    """Return Dec 2026 HDFC bank CSV, expected D2C flows, and 2-GSTP Pod queue."""
    return load_sample_bank_bundle()


@app.post("/api/v1/banking/reconcile")
def banking_reconcile_endpoint(payload: BankReconRequest) -> JSONResponse:
    """Reconcile bank statement CSV/rows against UTRs and post balanced Dr == Cr ledger."""
    if payload.rail == BankRailType.CORPORATE_CONNECTED_BANKING_WEBHOOK:
        bf_client = BankingFeedClient(base_url=payload.provider_host)
        b_mode, b_host, bf_exs = bf_client.fetch_statement_or_simulate(
            account_masked=payload.account_masked,
            execute_live=payload.execute_live,
        )
        return _safe_response(
            BankReconResult(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                brand_name=payload.brand_name.strip(),
                bank_name=payload.bank_name.strip(),
                rail=payload.rail,
                banking_mode=b_mode,
                provider_host=b_host,
                books_balanced=True,
                exceptions=tuple(bf_exs),
                plain_english_summary=(
                    bf_exs[0].narration
                    if bf_exs
                    else "Live bank sync is disabled; upload a bank CSV statement."
                ),
            )
        )

    res = reconcile_bank_statement(payload)
    if payload.persist_audit and res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="bank_recon",
            entity_id=f"{payload.bank_name.strip()}:{payload.account_masked.strip()}",
            action="bank_recon_verified",
            actor="founder",
            detail=(
                f"{res.banking_mode}: matched {res.matched_count}/{res.rows_processed} rows, "
                f"closing balance Rs {res.computed_closing_balance} (Dr == Cr)."
            ),
        )
    return _safe_response(res)


@app.post("/api/v1/banking/upload-csv")
async def banking_upload_csv_endpoint(
    file: Annotated[UploadFile, File()],
    opening_balance: Annotated[str, Form()] = "0.00",
    brand_name: Annotated[str, Form()] = "Lemon Apparel Studio Pvt. Ltd.",
    bank_name: Annotated[str, Form()] = "HDFC Bank",
) -> JSONResponse:
    """Upload a Top-6 Indian bank statement .csv file and verify exact balances & UTRs."""
    filename = (file.filename or "statement.csv").strip()
    ext = Path(filename).suffix.lower()
    ct = (file.content_type or "").split(";", 1)[0].strip().lower()
    if ext != ".csv":
        return _bill_upload_error(
            f"Unsupported bank file extension '{ext or filename}'. Upload a .csv statement."
        )
    if ct and ct not in {"text/csv", "application/csv", "text/plain", "application/vnd.ms-excel", "application/octet-stream"}:
        return _bill_upload_error(
            f"Unsupported MIME type '{ct}'. Upload a valid .csv bank statement."
        )

    raw_bytes = await file.read(MAX_BANK_CSV_BYTES + 1)
    if not raw_bytes:
        return _bill_upload_error("Uploaded bank statement CSV is empty.")
    if len(raw_bytes) > MAX_BANK_CSV_BYTES:
        return _bill_upload_error("Uploaded bank statement CSV exceeds 5 MB limit.")

    try:
        open_dec = Decimal(opening_balance.strip() or "0.00")
    except Exception:
        return _bill_upload_error("Opening balance must be a valid Rupee number.")
    if not open_dec.is_finite() or abs(open_dec) > MAX_SAFE_MONEY:
        return _bill_upload_error("Opening balance must be a valid Rupee number.")

    csv_text = raw_bytes.decode("utf-8-sig", errors="replace")
    rows, errs = parse_bank_statement_csv(csv_text)
    if errs and not rows:
        return _bill_upload_error(errs[0])

    req = BankReconRequest(
        brand_name=brand_name,
        bank_name=bank_name,
        rail=BankRailType.CSV_STATEMENT_UPLOAD,
        opening_balance=open_dec,
        statement_csv=csv_text,
        persist_audit=False,
    )
    return _safe_response(reconcile_bank_statement(req))


@app.post("/api/v1/pod/evaluate")
def gstp_pod_evaluate_endpoint(payload: GSTPPodRequest) -> JSONResponse:
    """Evaluate 2-GSTP Salaried Pod staffing, crunch hours, Rs 5,999 economics & legal scope."""
    return _safe_response(evaluate_gstp_pod(payload))


@app.post("/api/v1/pod/policy-121-check")
def policy_121_check_endpoint(payload: Policy121CheckRequest) -> JSONResponse:
    """Audit Shopify Policy 1.2.1 billing isolation between Tier 1 App and Tier 2 Direct B2B."""
    return _safe_response(check_policy_1_2_1_isolation(payload))


# --- F12 Endpoints: Multi-Channel, Quick-Commerce, ISD GSTR-6 & E-Invoicing ---


@app.get("/api/v1/multichannel/sample-bundle")
def multichannel_sample_bundle_endpoint() -> dict[str, Any]:
    """Return Dec 2026 sample Amazon/Flipkart/Blinkit/Zepto, ISD GSTR-6 & E-Invoice bundle."""
    return load_sample_multichannel_bundle()


@app.post("/api/v1/multichannel/reconcile")
def multichannel_reconcile_endpoint(payload: MultiChannelReconRequest) -> JSONResponse:
    """Reconcile multi-channel & quick-commerce settlements, 0.5% TCS, APOB & Dr==Cr ledger."""
    res = reconcile_multichannel_and_tcs(payload)
    if payload.persist_audit and res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="multichannel_recon",
            entity_id=f"{payload.brand_name.strip()}:{payload.return_period}",
            action="multichannel_recon_verified",
            actor="founder",
            detail=(
                f"Verified {res.lines_processed} lines: net sales Rs {res.net_sales_revenue_inr}, "
                f"0.5% TCS Rs {res.total_statutory_tcs_inr}, stock transfer Rs {res.stock_transfer_value_inr}."
            ),
        )
    return _safe_response(res)


@app.post("/api/v1/multichannel/isd-gstr6")
def multichannel_isd_gstr6_endpoint(payload: ISDGstr6Request) -> JSONResponse:
    """Compute April 2025 mandatory ISD Form GSTR-6 pro-rata ITC distribution across GSTINs."""
    res = compute_isd_gstr6_distribution(payload)
    if payload.persist_audit and res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="isd_gstr6",
            entity_id=f"{res.isd_gstin}:{res.return_period}",
            action="isd_gstr6_computed",
            actor="founder",
            detail=(
                f"ISD GSTR-6 ({res.return_period}): Distributed Rs {res.total_distributed_eligible_itc} "
                f"eligible + Rs {res.total_distributed_ineligible_itc} Sec 17(5) ITC across "
                f"{len(res.branch_allocations)} branches."
            ),
        )
    return _safe_response(res)


@app.post("/api/v1/multichannel/einvoice-irn")
def multichannel_einvoice_irn_endpoint(payload: EInvoicePreFlightRequest) -> JSONResponse:
    """Validate Rule 48(4) E-Invoicing mandate, 6-digit HSN & >=Rs 10Cr 30-day IRP reporting rule."""
    res = generate_einvoice_irn_preflight(payload)
    if (
        payload.persist_audit
        and res.safe_end_state == SafeEndState.AUTO_VERIFIED
        and res.irn_preview
    ):
        get_workspace_store().record_audit_event(
            entity_type="einvoice_irn",
            entity_id=payload.doc_no.strip().upper(),
            action="einvoice_irn_preflight_ok",
            actor="founder",
            detail=(
                f"NIC E-Invoice pre-flight OK for {payload.doc_no.strip().upper()} ({res.fin_year}), "
                f"IRN preview: {res.irn_preview[:16]}..."
            ),
        )
    return _safe_response(res)


@app.post("/api/v1/multichannel/import-csv")
def multichannel_import_csv_endpoint(
    payload: MarketplaceCSVImportRequest,
) -> JSONResponse:
    """Import real Amazon/Flipkart tax & settlement CSVs and optionally reconcile 0.5% TCS."""
    if payload.channel not in {SalesChannel.AMAZON_IN, SalesChannel.FLIPKART}:
        ex = ReconciliationException(
            source="marketplace_csv_api",
            code="UNSUPPORTED_MARKETPLACE_CSV_CHANNEL",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=Decimal("0.00"),
            narration=(
                "UNSUPPORTED_MARKETPLACE_CSV_CHANNEL: CSV import supports only "
                f"amazon_in and flipkart, got '{payload.channel.value}'."
            ),
        )
        return _safe_response(
            MarketplaceCSVImportResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                channel=payload.channel,
                exceptions=(ex,),
                plain_english_summary=ex.narration,
            )
        )

    try:
        parse_exceptions: list[ReconciliationException] = []
        warnings: list[str] = []
        parse_summary: dict[str, Any] = {}

        if payload.channel == SalesChannel.AMAZON_IN:
            mtr = parse_amazon_mtr_csv(payload.tax_report_csv)
            settlement = (
                parse_amazon_settlement_csv(payload.settlement_csv)
                if payload.settlement_csv.strip()
                else None
            )
            tax_report_exceptions = list(mtr.exceptions)
            parse_exceptions.extend(tax_report_exceptions)
            warnings.extend(mtr.warnings)
            rows_parsed = len(mtr.rows)
            if settlement is not None:
                parse_exceptions.extend(settlement.exceptions)
                warnings.extend(settlement.warnings)
            lines, bridge_exceptions = build_amazon_multichannel_lines(
                mtr,
                settlement,
                default_dispatch_state=payload.default_dispatch_state,
            )
            parse_exceptions.extend(bridge_exceptions)
            parse_summary = {
                "parser": "amazon_mtr",
                "detected_segment": mtr.detected_segment,
                "rows_parsed": rows_parsed,
                "b2b_row_count": mtr.b2b_row_count,
                "b2c_row_count": mtr.b2c_row_count,
                "shipment_rows": mtr.shipment_rows,
                "refund_rows": mtr.refund_rows,
                "cancelled_rows_skipped": mtr.cancelled_rows_skipped,
                "free_replacement_rows_skipped": mtr.free_replacement_rows_skipped,
                "gross_taxable_value": str(mtr.gross_taxable_value),
                "returns_taxable_value": str(mtr.returns_taxable_value),
                "net_taxable_value": str(mtr.net_taxable_value),
                "net_cgst": str(mtr.net_cgst),
                "net_sgst": str(mtr.net_sgst),
                "net_igst": str(mtr.net_igst),
                "net_cess": str(mtr.net_cess),
                "net_total_tax": str(mtr.net_total_tax),
                "tcs_reported_in_mtr": str(mtr.tcs_reported_in_mtr),
                "tax_report_safe_end_state": mtr.safe_end_state.value,
            }
            if settlement is not None:
                parse_summary.update(
                    {
                        "settlement_format_detected": settlement.format_detected,
                        "settlement_safe_end_state": settlement.safe_end_state.value,
                        "settlement_rows_parsed": len(settlement.rows),
                        "settlement_currency": settlement.currency,
                        "settlement_gross_product_sales": str(
                            settlement.gross_product_sales
                        ),
                        "settlement_refund_product_sales": str(
                            settlement.refund_product_sales
                        ),
                        "settlement_commission_and_selling_fees": str(
                            settlement.commission_and_selling_fees
                        ),
                        "settlement_commission_gst": str(settlement.commission_gst),
                        "settlement_tcs_deducted": str(settlement.tcs_deducted),
                        "settlement_tds_194o_deducted": str(
                            settlement.tds_194o_deducted
                        ),
                        "settlement_net_payout_amount": str(
                            settlement.net_payout_amount
                        ),
                    }
                )
        else:
            sales = parse_flipkart_sales_csv(payload.tax_report_csv)
            settlement = (
                parse_flipkart_settlement_csv(payload.settlement_csv)
                if payload.settlement_csv.strip()
                else None
            )
            parse_exceptions.extend(sales.exceptions)
            warnings.extend(sales.warnings)
            rows_parsed = len(sales.rows)
            if settlement is not None:
                parse_exceptions.extend(settlement.exceptions)
                warnings.extend(settlement.warnings)
            lines, bridge_exceptions = build_flipkart_multichannel_lines(
                sales,
                settlement,
                default_dispatch_state=payload.default_dispatch_state,
            )
            parse_exceptions.extend(bridge_exceptions)
            parse_summary = {
                "parser": "flipkart_sales",
                "rows_parsed": rows_parsed,
                "sale_rows": sales.sale_rows,
                "return_rows": sales.return_rows,
                "cancelled_rows_skipped": sales.cancelled_rows_skipped,
                "b2b_row_count": sales.b2b_row_count,
                "b2c_row_count": sales.b2c_row_count,
                "gross_taxable_value": str(sales.gross_taxable_value),
                "returns_taxable_value": str(sales.returns_taxable_value),
                "net_taxable_value": str(sales.net_taxable_value),
                "net_cgst": str(sales.net_cgst),
                "net_sgst": str(sales.net_sgst),
                "net_igst": str(sales.net_igst),
                "net_cess": str(sales.net_cess),
                "net_total_tax": str(sales.net_total_tax),
                "tcs_total": str(sales.tcs_total),
                "tcs_cgst": str(sales.tcs_cgst),
                "tcs_sgst": str(sales.tcs_sgst),
                "tcs_igst": str(sales.tcs_igst),
                "tds_194o_total": str(sales.tds_194o_total),
                "marketplace_fee_total": str(sales.marketplace_fee_total),
                "marketplace_fee_gst_total": str(sales.marketplace_fee_gst_total),
                "bank_settlement_total": str(sales.bank_settlement_total),
                "has_settlement_columns": sales.has_settlement_columns,
                "tax_report_safe_end_state": sales.safe_end_state.value,
            }
            if settlement is not None:
                parse_summary.update(
                    {
                        "settlement_rows_parsed": len(settlement.rows),
                        "settlement_safe_end_state": settlement.safe_end_state.value,
                        "settlement_total_marketplace_fee": str(
                            settlement.total_marketplace_fee
                        ),
                        "settlement_total_marketplace_fee_gst": str(
                            settlement.total_marketplace_fee_gst
                        ),
                        "settlement_total_tcs": str(settlement.total_tcs),
                        "settlement_total_tds_194o": str(settlement.total_tds_194o),
                        "settlement_total_bank_settlement": str(
                            settlement.total_bank_settlement
                        ),
                    }
                )
    except ValueError as exc:
        ex = ReconciliationException(
            source="marketplace_csv_api",
            code="INVALID_MARKETPLACE_CSV_FORMAT",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=Decimal("0.00"),
            narration=f"INVALID_MARKETPLACE_CSV_FORMAT: {exc}",
        )
        return _safe_response(
            MarketplaceCSVImportResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                channel=payload.channel,
                exceptions=(ex,),
                plain_english_summary=ex.narration,
            )
        )

    reconciliation = None
    has_hard_parse_block = any(
        ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in parse_exceptions
    )
    if len(lines) == 0 and not has_hard_parse_block:
        parse_exceptions.append(
            ReconciliationException(
                source="marketplace_csv_api",
                code="EMPTY_MARKETPLACE_CSV_DATA",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=Decimal("0.00"),
                narration=(
                    "No reconcilable marketplace sales/return lines were produced from "
                    "the uploaded CSV."
                ),
            )
        )
    if payload.reconcile and not has_hard_parse_block and len(lines) >= 1:
        reconciliation = reconcile_multichannel_and_tcs(
            MultiChannelReconRequest(
                brand_name=payload.brand_name,
                return_period=payload.return_period,
                recon_date=payload.recon_date,
                aato_inr=payload.aato_inr,
                ever_crossed_5cr_since_2017=payload.ever_crossed_5cr_since_2017,
                registered_state_gstins=payload.registered_state_gstins,
                lines=lines,
                persist_audit=False,
            )
        )
        parse_exceptions.extend(reconciliation.exceptions)
        warnings.extend(reconciliation.warnings)

    if any(
        ex.severity == SafeEndState.HARD_INTEGRITY_BLOCK for ex in parse_exceptions
    ) or (
        reconciliation is not None
        and (
            reconciliation.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK
            or not reconciliation.books_balanced
        )
    ):
        final_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif any(
        ex.severity == SafeEndState.NEEDS_REVIEW for ex in parse_exceptions
    ) or (
        reconciliation is not None
        and reconciliation.safe_end_state == SafeEndState.NEEDS_REVIEW
    ):
        final_state = SafeEndState.NEEDS_REVIEW
    else:
        final_state = SafeEndState.AUTO_VERIFIED

    if final_state == SafeEndState.AUTO_VERIFIED:
        summary = (
            f"Imported {rows_parsed} {payload.channel.value} CSV row(s) into {len(lines)} "
            "grouped channel line(s)"
        )
        if reconciliation is not None:
            summary += (
                f"; reconciled with Rs {reconciliation.net_sales_revenue_inr} net sales, "
                f"Rs {reconciliation.total_statutory_tcs_inr} statutory 0.5% TCS and "
                "Dr == Cr books balanced."
            )
        else:
            summary += "."
    elif parse_exceptions:
        summary = parse_exceptions[0].narration
    else:
        summary = "Marketplace CSV import requires review."

    if payload.persist_audit and final_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="marketplace_csv_import",
            entity_id=f"{payload.channel.value}:{payload.return_period}",
            action="marketplace_csv_import_verified",
            actor="founder",
            detail=(
                f"Imported {rows_parsed} {payload.channel.value} CSV rows into "
                f"{len(lines)} lines; final state auto_verified."
            ),
        )

    response = MarketplaceCSVImportResponse(
        safe_end_state=final_state,
        channel=payload.channel,
        rows_parsed=rows_parsed,
        lines_generated=tuple(lines),
        parse_summary=parse_summary,
        reconciliation=reconciliation,
        warnings=tuple(warnings),
        exceptions=tuple(parse_exceptions),
        plain_english_summary=summary,
    )
    return _safe_response(response)


# --- F13 Endpoints: ROC Compliance Data Room, DIR-3 KYC & 0%-Commission CA/CS Handoff ---


@app.get("/api/v1/roc/sample-bundle")
def roc_sample_bundle_endpoint() -> dict[str, Any]:
    """Return FY 2025-26 ROC, G.S.R. 943(E) DIR-3 KYC & 0%-commission CA/CS presets."""
    return load_sample_roc_bundle()


@app.post("/api/v1/roc/evaluate")
def roc_evaluate_endpoint(payload: ROCComplianceRequest) -> JSONResponse:
    """Evaluate MCA/ROC filings (INC-20A, AOC-4, MGT-7A, MSME-1, LLP Rule 24 & Sec 403 fees)."""
    res = evaluate_roc_compliance(payload)
    if payload.persist_audit and res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="roc_compliance",
            entity_id=payload.cin_or_llpin.strip().upper() or payload.brand_name.strip(),
            action="roc_compliance_verified",
            actor="founder",
            detail=(
                f"Verified ROC checklist for {res.brand_name} ({res.entity_type.value}, "
                f"{res.annual_return_form or 'N/A'}): Rs {res.total_accrued_late_fee_inr} late fees."
            ),
        )
    return _safe_response(res)


@app.post("/api/v1/roc/dir3-kyc")
def roc_dir3_kyc_endpoint(payload: Dir3KycRequest) -> JSONResponse:
    """Evaluate MCA G.S.R. 943(E) triennial DIR-3 KYC + 30-day contact change filings."""
    res = evaluate_dir3_kyc(payload)
    if payload.persist_audit and res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        get_workspace_store().record_audit_event(
            entity_type="dir3_kyc",
            entity_id=res.brand_name,
            action="dir3_kyc_verified",
            actor="founder",
            detail=(
                f"Verified {res.directors_checked} Director DIN(s) under G.S.R. 943(E): "
                "Rs 0.00 reactivation fee exposure."
            ),
        )
    return _safe_response(res)


@app.post("/api/v1/roc/ca-handoff")
def roc_ca_handoff_endpoint(payload: CACSHandoffRequest) -> JSONResponse:
    """Assemble 0%-commission, ICAI/Sec 144 compliant CA/CS Data Room package with SHA-256."""
    store = get_workspace_store()
    ws = store.get_workspace_state() if payload.include_workspace_books else None
    res = build_ca_cs_data_room_handoff(payload, workspace_state=ws)
    try:
        periods = store.list_return_periods()
    except Exception:
        periods = []
    latest_period = periods[0] if periods else date.today().strftime("%m%Y")
    res = res.model_copy(
        update={
            "audit_pack_download_url": f"/api/v1/export/ca-audit-pack/{latest_period}",
        }
    )
    if payload.persist_audit and res.safe_end_state == SafeEndState.AUTO_VERIFIED:
        store.record_audit_event(
            entity_type="ca_cs_handoff",
            entity_id=f"{res.brand_name}:{res.fy_label}",
            action="ca_cs_dataroom_packaged",
            actor="founder",
            detail=(
                f"Packaged 0%-commission Data Room for {res.practitioner_name} ({res.fy_label}), "
                f"SHA-256: {res.bundle_sha256[:16]}..."
            ),
        )
    return _safe_response(res)


# --- Guided Browser Co-Pilot ("Browser Use") Endpoints ---


@app.get("/api/v1/browser/playbooks")
def browser_playbooks_endpoint() -> dict[str, Any]:
    """Return supported gov.in portal playbooks, live Playwright runtime status, and recent sessions."""
    playbooks = [p.model_dump(mode="json") for p in list_portal_playbooks()]
    runtime = get_runtime_capabilities().model_dump(mode="json")
    recent = [s.model_dump(mode="json") for s in get_workspace_store().list_browser_sessions(limit=10)]
    return {
        "playbooks": playbooks,
        "runtime": runtime,
        "recent_sessions": recent,
    }


@app.get("/api/v1/browser/sessions")
def browser_sessions_list_endpoint() -> dict[str, Any]:
    """List saved Guided Browser Co-Pilot sessions."""
    sessions = get_workspace_store().list_browser_sessions(limit=15)
    return {
        "count": len(sessions),
        "sessions": [s.model_dump(mode="json") for s in sessions],
    }


@app.post("/api/v1/browser/sessions/start")
def browser_session_start_endpoint(payload: BrowserSessionStartRequest) -> JSONResponse:
    """Run deterministic gov.in pre-flight checks and optionally open a visible live browser window."""
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    session_id = f"BRW-{uuid.uuid4().hex[:10].upper()}"
    state = build_portal_session_plan(payload, session_id=session_id, now_iso=now_iso)

    if state.session_status != "preflight_blocked" and payload.live_browser:
        runtime = get_browser_runtime()
        allow_any = payload.portal_type == BrowserPortalType.CUSTOM_WEBSITE
        try:
            ok, msg = runtime.start_live_session(
                session_id, state.portal_url, allow_any_public_https=allow_any
            )
        except TypeError:
            ok, msg = runtime.start_live_session(session_id, state.portal_url)
        if ok:
            reader = getattr(runtime, "read_page_snapshot", None)
            snap = reader(session_id) if callable(reader) else None
            state = state.model_copy(
                update={
                    "mode": "live_browser",
                    "live_browser_active": True,
                    "last_page_snapshot": snap,
                    "plain_english_summary": (
                        f"Opened visible browser window on {state.portal_title}. "
                        f"First active step: {state.steps[state.current_step_index].title}"
                    ),
                }
            )
        else:
            state = state.model_copy(
                update={
                    "mode": "guided_preview",
                    "live_browser_active": False,
                    "preflight_warnings": (*state.preflight_warnings, msg),
                    "plain_english_summary": (
                        f"Could not open live browser window ({msg}). Continuing cleanly in Guided Preview mode."
                    ),
                }
            )

    saved = get_workspace_store().save_browser_session(
        state, action="session_started", actor="founder"
    )
    return _safe_response(saved)


@app.post("/api/v1/browser/sessions/{session_id}/advance")
def browser_session_advance_endpoint(
    session_id: str, payload: BrowserStepAdvanceRequest
) -> JSONResponse:
    """Apply safe prefill fields (if live & ready) and advance one step, enforcing Human Gates."""
    store = get_workspace_store()
    current_state = store.get_browser_session(session_id)
    if current_state is None:
        return JSONResponse(status_code=404, content={"error": f"Browser session '{session_id}' not found."})

    applied_keys: set[str] = set()
    prefill_note = ""
    if (
        not payload.auto_bypass_human_gate
        and current_state.session_status == "ready_to_prefill"
        and current_state.live_browser_active
        and 0 <= current_state.current_step_index < len(current_state.steps)
    ):
        active_step = current_state.steps[current_state.current_step_index]
        if active_step.kind == BrowserStepKind.AUTO_PREFILL and active_step.fields_to_fill:
            applied_keys, prefill_note = get_browser_runtime().prefill_step_fields(
                session_id, active_step.fields_to_fill
            )

    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    updated = advance_portal_session(
        current_state,
        payload,
        prefill_applied_keys=applied_keys,
        prefill_note=prefill_note,
        now_iso=now_iso,
    )
    saved = store.save_browser_session(updated, action="step_advanced", actor="founder")
    return _safe_response(saved)


@app.post("/api/v1/browser/sessions/{session_id}/ask-helper")
def browser_session_ask_helper_endpoint(
    session_id: str, payload: BrowserHelperAskRequest
) -> JSONResponse:
    """Answer founder questions about the current portal step while refusing bypass attempts."""
    state = get_workspace_store().get_browser_session(session_id)
    if state is None:
        return JSONResponse(status_code=404, content={"error": f"Browser session '{session_id}' not found."})
    resp = answer_portal_step_question(state, payload.question)
    return JSONResponse(status_code=200, content=resp.model_dump(mode="json"))


@app.post("/api/v1/browser/sessions/{session_id}/close")
def browser_session_close_endpoint(session_id: str) -> JSONResponse:
    """Close any open visible browser window and mark the session closed in SQLite."""
    store = get_workspace_store()
    state = store.get_browser_session(session_id)
    if state is None:
        return JSONResponse(status_code=404, content={"error": f"Browser session '{session_id}' not found."})
    get_browser_runtime().close_session(session_id)
    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    closed_state = state.model_copy(
        update={
            "live_browser_active": False,
            "session_status": "closed",
            "waiting_for_human_gate": False,
            "plain_english_summary": "Closed the browser co-pilot session cleanly.",
            "updated_at": now_iso,
        }
    )
    saved = store.save_browser_session(closed_state, action="session_closed", actor="founder")
    return JSONResponse(status_code=200, content=saved.model_dump(mode="json"))


@app.post("/api/v1/browser/sessions/{session_id}/navigate")
def browser_session_navigate_endpoint(
    session_id: str, payload: BrowserNavigateRequest
) -> JSONResponse:
    """Navigate the browser session to any safe public https:// URL."""
    store = get_workspace_store()
    state = store.get_browser_session(session_id)
    if state is None:
        return JSONResponse(status_code=404, content={"error": f"Browser session '{session_id}' not found."})

    try:
        safe_url = validate_public_web_url(payload.url)
    except ValueError as exc:
        return _safe_response(
            BrowserActionResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                session_id=session_id,
                action_type="navigate",
                executed=False,
                plain_english_message=str(exc),
            )
        )

    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if state.live_browser_active:
        ok, snap, msg = get_browser_runtime().navigate_session(session_id, safe_url)
        executed = ok
    else:
        host = urlparse(safe_url).hostname or safe_url
        snap = BrowserPageSnapshot(
            url=safe_url,
            title=f"Preview Target: {host}",
            text_excerpt=(
                f"Guided Preview ready on {safe_url}. Start Live Browser Co-Pilot to interact with this site in Chromium."
            ),
            detected_human_gate=False,
            captured_at=now_iso,
        )
        executed = True
        msg = f"Updated session target URL to {safe_url} cleanly."

    updated = state.model_copy(
        update={
            "portal_url": safe_url,
            "last_page_snapshot": snap,
            "updated_at": now_iso,
        }
    )
    store.save_browser_session(updated, action="navigated", actor="founder")

    gate_found = bool(snap and snap.detected_human_gate)
    end_state = (
        SafeEndState.NEEDS_REVIEW
        if gate_found or not executed
        else SafeEndState.AUTO_VERIFIED
    )
    return _safe_response(
        BrowserActionResponse(
            safe_end_state=end_state,
            session_id=session_id,
            action_type="navigate",
            executed=executed,
            page_snapshot=snap,
            plain_english_message=(
                f"{msg} Human Gate detected ({snap.detected_human_gate_reason}) — please handle that directly."
                if gate_found and snap is not None
                else msg
            ),
        )
    )


@app.post("/api/v1/browser/sessions/{session_id}/read-page")
def browser_session_read_page_endpoint(session_id: str) -> JSONResponse:
    """Read the current page title, safe visible text excerpt, and detect any Human Gate."""
    store = get_workspace_store()
    state = store.get_browser_session(session_id)
    if state is None:
        return JSONResponse(status_code=404, content={"error": f"Browser session '{session_id}' not found."})

    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if state.live_browser_active:
        snap = get_browser_runtime().read_page_snapshot(session_id)
        if snap is None:
            return _safe_response(
                BrowserActionResponse(
                    safe_end_state=SafeEndState.NEEDS_REVIEW,
                    session_id=session_id,
                    action_type="read_page",
                    executed=False,
                    plain_english_message="Could not read live browser page right now.",
                )
            )
    else:
        host = urlparse(state.portal_url).hostname or state.portal_url
        snap = state.last_page_snapshot or BrowserPageSnapshot(
            url=state.portal_url,
            title=f"Preview Mode: {host}",
            text_excerpt=(
                f"Guided Preview active on {state.portal_url}. Step: {state.steps[state.current_step_index].title}"
            ),
            detected_human_gate=state.waiting_for_human_gate,
            detected_human_gate_reason=state.active_human_gate_reason,
            captured_at=now_iso,
        )

    updated = state.model_copy(update={"last_page_snapshot": snap, "updated_at": now_iso})
    store.save_browser_session(updated, action="page_read", actor="founder")
    end_state = SafeEndState.NEEDS_REVIEW if snap.detected_human_gate else SafeEndState.AUTO_VERIFIED
    msg = (
        f"Read '{snap.title or snap.url}'. Human Gate detected: {snap.detected_human_gate_reason}"
        if snap.detected_human_gate
        else f"Read '{snap.title or snap.url}' cleanly."
    )
    return _safe_response(
        BrowserActionResponse(
            safe_end_state=end_state,
            session_id=session_id,
            action_type="read_page",
            executed=True,
            page_snapshot=snap,
            plain_english_message=msg,
        )
    )


@app.post("/api/v1/browser/sessions/{session_id}/action")
def browser_session_action_endpoint(
    session_id: str, payload: BrowserActionRequest
) -> JSONResponse:
    """Perform a safe browser action (navigate, click_text, fill_label) while blocking auth/CAPTCHA/payment targets."""
    store = get_workspace_store()
    state = store.get_browser_session(session_id)
    if state is None:
        return JSONResponse(status_code=404, content={"error": f"Browser session '{session_id}' not found."})

    act_type = payload.action_type.strip().lower()
    if act_type not in {"navigate", "click_text", "fill_label"}:
        return _safe_response(
            BrowserActionResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                session_id=session_id,
                action_type=act_type,
                executed=False,
                plain_english_message="Unsupported browser action. Use navigate, click_text, or fill_label.",
            )
        )

    try:
        if act_type == "navigate":
            validate_public_web_url(payload.target)
        elif not is_safe_action_target(payload.target):
            raise ValueError(
                f"Blocked unsafe action target '{payload.target}'. Lemon never clicks or fills CAPTCHA, OTP, Aadhaar, password, DSC, or payment fields."
            )
        ok, snap, msg = get_browser_runtime().perform_safe_action(
            session_id, act_type, payload.target, payload.value
        )
    except ValueError as exc:
        return _safe_response(
            BrowserActionResponse(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                session_id=session_id,
                action_type=act_type,
                executed=False,
                plain_english_message=str(exc),
            )
        )

    now_iso = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if snap is not None:
        updated = state.model_copy(
            update={
                "portal_url": snap.url or state.portal_url,
                "last_page_snapshot": snap,
                "updated_at": now_iso,
            }
        )
        store.save_browser_session(updated, action=f"action_{act_type}", actor="founder")

    gate_found = bool(snap and snap.detected_human_gate)
    end_state = (
        SafeEndState.AUTO_VERIFIED
        if (ok and not gate_found)
        else SafeEndState.NEEDS_REVIEW
    )
    return _safe_response(
        BrowserActionResponse(
            safe_end_state=end_state,
            session_id=session_id,
            action_type=act_type,
            executed=ok,
            page_snapshot=snap,
            plain_english_message=msg,
        )
    )
