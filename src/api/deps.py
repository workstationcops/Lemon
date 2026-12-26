"""Shared runtime state, dependency accessors, and response helpers for FastAPI routers.

Keeps singleton WorkspaceStore caching, mail/browser overrides, and path constants in one
place so domain routers never import ``src.api.main`` (avoiding circular imports).
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from src.ai.bill_extractor import extract_purchase_bill
from src.ai.browser_agent import BrowserAgent, get_default_browser_agent
from src.ai.browser_copilot import BrowserCopilotRuntime, get_default_browser_runtime
from src.ai.gateway import AIGateway
from src.ai.gmail_connector import ComposioGmailClient
from src.ai.gmail_signin import GmailSignIn
from src.ai.imap_connector import LocalIMAPClient
from src.ai.razorpay_client import RazorpayClient
from src.ai.shiprocket_client import ShiprocketClient
from src.ai.shopify_graphql import ShopifyGraphQLClient
from src.db.store import WorkspaceStore, resolve_default_db_path
from src.ingest.purchase_bills import load_sample_purchase_bill_texts
from src.paths import get_resource_root
from src.schema import (
    PurchaseBillDraft,
    PurchaseBillSource,
    SafeEndState,
)

ROOT = get_resource_root()
STATIC_DIR = ROOT / "src" / "api" / "static"
SAMPLE_DIR = ROOT / "datasets" / "sample_d2c_month"
FEATURE_LIST_PATH = ROOT / "feature_list.json"
HARNESS_REPORT_PATH = ROOT / "reports" / "latest_harness_report.md"
DEFAULT_DB_PATH = resolve_default_db_path()

_APP_REF: FastAPI | None = None
_WORKSPACE_STORE_OVERRIDE: WorkspaceStore | None = None
_WORKSPACE_STORE_CACHE: WorkspaceStore | None = None
_WORKSPACE_STORE_CACHE_PATH: Path | None = None
_WORKSPACE_STORE_LOCK = threading.Lock()
_GMAIL_CLIENT_OVERRIDE: ComposioGmailClient | None = None
_GMAIL_SIGN_IN = GmailSignIn()
_IMAP_CLIENT_OVERRIDE: LocalIMAPClient | None = None
_BROWSER_RUNTIME_OVERRIDE: Any = None
_BROWSER_AGENT_OVERRIDE: BrowserAgent | None = None
_SHOPIFY_CLIENT_OVERRIDE: ShopifyGraphQLClient | None = None
_RAZORPAY_CLIENT_OVERRIDE: RazorpayClient | None = None
_SHIPROCKET_CLIENT_OVERRIDE: ShiprocketClient | None = None


def register_app(application: FastAPI) -> None:
    """Register the FastAPI app so store accessors can sync ``app.state.workspace_store``."""
    global _APP_REF
    _APP_REF = application


def _sync_app_store(store: WorkspaceStore | None) -> None:
    if _APP_REF is not None:
        _APP_REF.state.workspace_store = store


def has_workspace_store_override() -> bool:
    return _WORKSPACE_STORE_OVERRIDE is not None


def set_browser_runtime(runtime: Any) -> None:
    """Override the live Playwright runtime manager (used by isolated tests)."""
    global _BROWSER_RUNTIME_OVERRIDE
    _BROWSER_RUNTIME_OVERRIDE = runtime


def get_browser_runtime() -> BrowserCopilotRuntime | Any:
    """Return active BrowserCopilotRuntime manager."""
    if _BROWSER_RUNTIME_OVERRIDE is not None:
        return _BROWSER_RUNTIME_OVERRIDE
    return get_default_browser_runtime()


def set_browser_agent(agent: BrowserAgent | None) -> None:
    """Override the website agent of Ask Lemon (used by isolated tests)."""
    global _BROWSER_AGENT_OVERRIDE
    _BROWSER_AGENT_OVERRIDE = agent


def get_browser_agent() -> BrowserAgent:
    return _BROWSER_AGENT_OVERRIDE or get_default_browser_agent()


def set_gmail_client(client: ComposioGmailClient | None) -> None:
    """Override the Composio Gmail connector client (used by isolated tests)."""
    global _GMAIL_CLIENT_OVERRIDE
    _GMAIL_CLIENT_OVERRIDE = client


def get_gmail_client() -> ComposioGmailClient:
    """Return the active Composio Gmail client (re-reading .env cleanly unless overridden)."""
    if _GMAIL_CLIENT_OVERRIDE is not None:
        return _GMAIL_CLIENT_OVERRIDE
    return ComposioGmailClient()


def set_gmail_sign_in(sign_in: GmailSignIn | None) -> None:
    """Override the "Connect Gmail" sign-in (used by isolated tests)."""
    global _GMAIL_SIGN_IN
    _GMAIL_SIGN_IN = sign_in or GmailSignIn()


def get_gmail_sign_in() -> GmailSignIn:
    """The sign-ins that are open right now, kept for as long as Lemon runs."""
    return _GMAIL_SIGN_IN


def set_imap_client(client: LocalIMAPClient | None) -> None:
    """Override the direct local IMAP connector client (used by isolated tests)."""
    global _IMAP_CLIENT_OVERRIDE
    _IMAP_CLIENT_OVERRIDE = client


def get_imap_client() -> LocalIMAPClient:
    """Return the active local IMAP client (re-reading .env cleanly unless overridden)."""
    if _IMAP_CLIENT_OVERRIDE is not None:
        return _IMAP_CLIENT_OVERRIDE
    return LocalIMAPClient()


def set_shopify_client(client: ShopifyGraphQLClient | None) -> None:
    """Override the live Shopify GraphQL client (used by isolated tests)."""
    global _SHOPIFY_CLIENT_OVERRIDE
    _SHOPIFY_CLIENT_OVERRIDE = client


def get_shopify_client(**login: str) -> ShopifyGraphQLClient:
    """Return the Shopify client for the saved login, or for ``login`` before it is saved."""
    if _SHOPIFY_CLIENT_OVERRIDE is not None:
        return _SHOPIFY_CLIENT_OVERRIDE
    return ShopifyGraphQLClient(**login)  # type: ignore[arg-type]


def set_razorpay_client(client: RazorpayClient | None) -> None:
    """Override the live Razorpay REST client (used by isolated tests)."""
    global _RAZORPAY_CLIENT_OVERRIDE
    _RAZORPAY_CLIENT_OVERRIDE = client


def get_razorpay_client(**login: str) -> RazorpayClient:
    """Return the Razorpay client for the saved login, or for ``login`` before it is saved."""
    if _RAZORPAY_CLIENT_OVERRIDE is not None:
        return _RAZORPAY_CLIENT_OVERRIDE
    return RazorpayClient(**login)  # type: ignore[arg-type]


def set_shiprocket_client(client: ShiprocketClient | None) -> None:
    """Override the live Shiprocket REST client (used by isolated tests)."""
    global _SHIPROCKET_CLIENT_OVERRIDE
    _SHIPROCKET_CLIENT_OVERRIDE = client


def get_shiprocket_client(**login: str) -> ShiprocketClient:
    """Return the Shiprocket client for the saved login, or for ``login`` before it is saved."""
    if _SHIPROCKET_CLIENT_OVERRIDE is not None:
        return _SHIPROCKET_CLIENT_OVERRIDE
    return ShiprocketClient(**login)  # type: ignore[arg-type]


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
        _sync_app_store(store)
        return store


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
