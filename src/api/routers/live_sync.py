"""Domain FastAPI router: Live 1-click store & payout sync (Shopify, Razorpay, Shiprocket).

Zero HTTP imports here (all network calls live strictly inside src/ai/ clients).
Zero float() calls or float literals (strict Decimal only).
"""

from __future__ import annotations

import calendar
from datetime import date
import os

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from src import secrets as secret_store
from src.ai.hsn_decisions import attach_shopify_hsn_suggestions
from src.api.deps import (
    _safe_response,
    get_razorpay_client,
    get_shiprocket_client,
    get_shopify_client,
    get_workspace_store,
)
from src.db.filing_repo import OldMonthWouldBeReplacedError
from src.db.migrations import normalize_return_period
from src.engine.shopify_sync import (
    audit_shopify_catalog,
    parse_shopify_catalog_json,
    validate_shop_domain,
    validate_shopify_api_version,
)
from src.ingest.live_adapters import (
    parse_shiprocket_api_orders,
    parse_shopify_graphql_orders,
)
from src.ingest.razorpay_csv import parse_razorpay_recon_api_payload
from src.ingest.shopify_csv import normalize_order_id
from src.schema import (
    LiveProviderName,
    LiveProviderStatus,
    LiveShopifyCatalogPullRequest,
    LiveSyncCredentialRequest,
    LiveSyncMonthRequest,
    LiveSyncMonthResponse,
    LiveSyncProviderOutcome,
    LiveSyncStatusResponse,
    LiveSyncTestResponse,
    RazorpaySettlement,
    SafeEndState,
    ShiprocketShipment,
    ShopifyAuditRequest,
    ShopifyOrder,
    ShopifyTaxMode,
    ShopifyVariantSnapshot,
    default_return_period,
    default_today_ist,
)

router = APIRouter()
_NO_STORE = {"Cache-Control": "no-store"}


def _is_global_offline() -> bool:
    dotenv = secret_store.load_dotenv()
    raw = os.getenv("LEMON_OFFLINE_MODE") or secret_store.get_setting("LEMON_OFFLINE_MODE", "", dotenv)
    return raw.strip() == "1"


def _period_date_bounds(return_period: str) -> tuple[date, date]:
    norm = normalize_return_period(return_period)
    if not norm:
        today = default_today_ist()
        month_start = date(today.year, today.month, 1)
        last_day = calendar.monthrange(today.year, today.month)[1]
        return month_start, date(today.year, today.month, last_day)
    month = int(norm[:2])
    year = int(norm[2:])
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def _iter_year_months(start_dt: date, end_dt: date) -> list[tuple[int, int]]:
    """Return every (year, month) touched by [start_dt, end_dt] inclusive."""
    months: list[tuple[int, int]] = []
    y, m = start_dt.year, start_dt.month
    while (y, m) <= (end_dt.year, end_dt.month):
        months.append((y, m))
        if m == 12:
            y += 1
            m = 1
        else:
            m += 1
    return months


def _last_sync_map() -> dict[str, tuple[str, str]]:
    """Return {provider: (newest_timestamp, detail)} from audit events (already newest-first)."""
    store = get_workspace_store()
    ws = store.get_workspace_state()
    found: dict[str, tuple[str, str]] = {}
    for ev in ws.audit_events:
        if ev.entity_type == "live_sync":
            key = ev.entity_id.strip().lower()
            if key not in found:
                found[key] = (ev.created_at, ev.detail)
    return found


def _build_sync_status() -> LiveSyncStatusResponse:
    dotenv = secret_store.load_dotenv()
    offline = _is_global_offline()
    last_map = _last_sync_map()

    shop_domain = secret_store.get_setting("SHOPIFY_SHOP_DOMAIN", "", dotenv).strip()
    shop_ver = secret_store.get_setting("SHOPIFY_API_VERSION", "2026-07", dotenv).strip() or "2026-07"
    shop_tok, _ = secret_store.get_secret("SHOPIFY_ADMIN_TOKEN", dotenv=dotenv)
    shop_cid, _ = secret_store.get_secret("SHOPIFY_CLIENT_ID", dotenv=dotenv)
    shop_csec, _ = secret_store.get_secret("SHOPIFY_CLIENT_SECRET", dotenv=dotenv)
    shop_has_cc = bool(shop_cid and shop_csec)
    shop_connected = bool(shop_domain and (shop_has_cc or shop_tok))
    shop_auth_mode = (
        "client_credentials" if shop_has_cc else ("legacy_token" if shop_tok else "")
    )
    shop_masked = (
        secret_store.mask_secret(shop_csec)
        if shop_has_cc
        else (secret_store.mask_secret(shop_tok) if shop_tok else "")
    )

    rzp_id, _ = secret_store.get_secret("RAZORPAY_KEY_ID", dotenv=dotenv)
    rzp_sec, _ = secret_store.get_secret("RAZORPAY_KEY_SECRET", dotenv=dotenv)
    rzp_connected = bool(rzp_id and rzp_sec)

    sr_email = secret_store.get_setting("SHIPROCKET_EMAIL", "", dotenv).strip()
    sr_pwd, _ = secret_store.get_secret("SHIPROCKET_PASSWORD", dotenv=dotenv)
    sr_connected = bool(sr_email and sr_pwd)

    providers = (
        LiveProviderStatus(
            provider=LiveProviderName.SHOPIFY,
            connected=shop_connected,
            label="Shopify Store",
            account_hint=shop_domain,
            masked_secret=shop_masked,
            auth_mode=shop_auth_mode,
            api_version=shop_ver,
            last_synced_at=last_map.get("shopify", ("", ""))[0],
            offline_blocked=offline,
        ),
        LiveProviderStatus(
            provider=LiveProviderName.RAZORPAY,
            connected=rzp_connected,
            label="Razorpay Payouts",
            account_hint=secret_store.mask_secret(rzp_id) if rzp_id else "",
            masked_secret=secret_store.mask_secret(rzp_sec) if rzp_sec else "",
            last_synced_at=last_map.get("razorpay", ("", ""))[0],
            offline_blocked=offline,
        ),
        LiveProviderStatus(
            provider=LiveProviderName.SHIPROCKET,
            connected=sr_connected,
            label="Shiprocket COD & Shipping",
            account_hint=sr_email,
            masked_secret=secret_store.mask_secret(sr_pwd) if sr_pwd else "",
            last_synced_at=last_map.get("shiprocket", ("", ""))[0],
            offline_blocked=offline,
        ),
    )
    last_summary = last_map.get("sync_month", ("", ""))[1]
    return LiveSyncStatusResponse(
        offline_mode=offline,
        any_connected=any(p.connected for p in providers),
        all_connected=all(p.connected for p in providers),
        providers=providers,
        last_sync_summary=last_summary,
    )


@router.get("/api/v1/live-sync/status")
def live_sync_status_endpoint() -> JSONResponse:
    """Return masked connection status for Shopify, Razorpay, and Shiprocket."""
    return JSONResponse(
        status_code=200,
        content=_build_sync_status().model_dump(mode="json"),
        headers=_NO_STORE,
    )


@router.post("/api/v1/live-sync/credentials")
def save_live_sync_credentials_endpoint(
    payload: LiveSyncCredentialRequest,
) -> JSONResponse:
    """Try the login, then store it in the OS keyring / local config (never SQLite).

    A login the provider refuses is not saved, so a typing mistake never looks connected.
    """
    offline = _is_global_offline()

    def must_work(ok: bool, message: str) -> None:
        if not ok:
            raise ValueError(f"{message} Nothing was saved.")

    try:
        if payload.provider == LiveProviderName.SHOPIFY:
            clean_domain, dom_err = validate_shop_domain(payload.shop_domain)
            if dom_err:
                raise ValueError(dom_err)
            ver = payload.api_version.strip() or "2026-07"
            ver_ok, ver_err = validate_shopify_api_version(ver)
            if not ver_ok and ver_err:
                raise ValueError(ver_err)
            cid = payload.client_id.strip()
            csec = payload.client_secret.strip()
            tok = payload.access_token.strip()
            saved_id, _ = secret_store.get_secret("SHOPIFY_CLIENT_ID")
            saved_secret, _ = secret_store.get_secret("SHOPIFY_CLIENT_SECRET")
            saved_token, _ = secret_store.get_secret("SHOPIFY_ADMIN_TOKEN")
            # Check everything first: a save that fails must not leave half a connection.
            if cid or csec:
                if not (cid or saved_id):
                    raise ValueError("Enter your Shopify Dev Dashboard Client ID.")
                if not (csec or saved_secret):
                    raise ValueError("Enter your Shopify Dev Dashboard Client Secret.")
            elif not tok and not saved_token and not (saved_id and saved_secret):
                raise ValueError(
                    "Enter your Shopify Dev Dashboard Client ID & Secret (2026+) or an existing custom app token."
                )
            if not offline:
                use_app = bool(cid or csec) or not (tok or saved_token)
                ok, _name, message = get_shopify_client(
                    client_id=(cid or saved_id) if use_app else "",
                    client_secret=(csec or saved_secret) if use_app else "",
                    access_token="" if use_app else (tok or saved_token),
                ).test_connection(shop_domain=clean_domain, api_version=ver)
                must_work(ok, message)
            secret_store.set_config_value("SHOPIFY_SHOP_DOMAIN", clean_domain)
            secret_store.set_config_value("SHOPIFY_API_VERSION", ver)
            if cid or csec:
                if cid:
                    secret_store.set_secret("SHOPIFY_CLIENT_ID", cid)
                if csec:
                    secret_store.set_secret("SHOPIFY_CLIENT_SECRET", csec)
                secret_store.delete_secret("SHOPIFY_ADMIN_TOKEN")
            elif tok:
                secret_store.set_secret("SHOPIFY_ADMIN_TOKEN", tok)
                secret_store.delete_secret("SHOPIFY_CLIENT_ID")
                secret_store.delete_secret("SHOPIFY_CLIENT_SECRET")
        elif payload.provider == LiveProviderName.RAZORPAY:
            kid = payload.key_id.strip()
            ksec = payload.key_secret.strip()
            use_id = kid or secret_store.get_secret("RAZORPAY_KEY_ID")[0]
            use_secret = ksec or secret_store.get_secret("RAZORPAY_KEY_SECRET")[0]
            if not use_id:
                raise ValueError("Enter your Razorpay Key ID.")
            if not use_secret:
                raise ValueError("Enter your Razorpay Key Secret.")
            if not offline:
                must_work(
                    *get_razorpay_client(key_id=use_id, key_secret=use_secret).test_connection()
                )
            if kid:
                secret_store.set_secret("RAZORPAY_KEY_ID", kid)
            if ksec:
                secret_store.set_secret("RAZORPAY_KEY_SECRET", ksec)
        elif payload.provider == LiveProviderName.SHIPROCKET:
            email = payload.email.strip()
            password = payload.password.strip()
            if not email or "@" not in email:
                raise ValueError("Enter a valid Shiprocket API user email address.")
            use_password = password or secret_store.get_secret("SHIPROCKET_PASSWORD")[0]
            if not use_password:
                raise ValueError("Enter your Shiprocket API user password.")
            if not offline:
                must_work(
                    *get_shiprocket_client(email=email, password=use_password).test_connection()
                )
            secret_store.set_config_value("SHIPROCKET_EMAIL", email)
            if password:
                secret_store.set_secret("SHIPROCKET_PASSWORD", password)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
                "error": str(exc),
            },
            headers=_NO_STORE,
        )

    return JSONResponse(
        status_code=200,
        content={
            "status": "saved",
            "login_checked": not offline,
            "provider": payload.provider.value,
            "sync_status": _build_sync_status().model_dump(mode="json"),
        },
        headers=_NO_STORE,
    )


# The logins that belong to one business: (name, secret keys, settings, settings that alone mean
# it is connected). Lemon's own AI keys are not here.
_BUSINESS_LOGINS: tuple[tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "Shopify",
        ("SHOPIFY_ADMIN_TOKEN", "SHOPIFY_CLIENT_ID", "SHOPIFY_CLIENT_SECRET"),
        ("SHOPIFY_SHOP_DOMAIN", "SHOPIFY_API_VERSION"),
        ("SHOPIFY_SHOP_DOMAIN",),
    ),
    ("Razorpay", ("RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET"), (), ()),
    ("Shiprocket", ("SHIPROCKET_PASSWORD",), ("SHIPROCKET_EMAIL",), ("SHIPROCKET_EMAIL",)),
    (
        "Email inbox",
        ("LEMON_IMAP_APP_PASSWORD",),
        ("LEMON_IMAP_EMAIL", "LEMON_IMAP_HOST", "LEMON_IMAP_PORT", "LEMON_IMAP_FOLDER"),
        ("LEMON_IMAP_EMAIL",),
    ),
    ("Gmail", ("COMPOSIO_API_KEY",), ("COMPOSIO_USER_ID", "COMPOSIO_AUTH_CONFIG_ID"), ()),
    (
        "Bank feed",
        ("LEMON_BANKING_API_KEY", "LEMON_BANKING_API_SECRET"),
        ("LEMON_BANKING_BASE_URL",),
        (),
    ),
)


def saved_business_logins() -> list[str]:
    """Names of the store, payment, shipping, email and bank logins saved on this computer."""
    dotenv = secret_store.load_dotenv()
    return [
        name
        for name, secrets, _settings, telling in _BUSINESS_LOGINS
        if any(secret_store.get_secret(key, dotenv=dotenv)[0] for key in secrets)
        or any(secret_store.get_setting(key, "", dotenv).strip() for key in telling)
    ]


def forget_business_logins() -> None:
    """Delete those logins, so a new business never pulls the old one's sales."""
    for _name, secrets, settings, _telling in _BUSINESS_LOGINS:
        for key in secrets:
            secret_store.delete_secret(key)
        for key in settings:
            secret_store.delete_config_value(key)


@router.delete("/api/v1/live-sync/credentials/{provider}")
def delete_live_sync_credentials_endpoint(provider: str) -> JSONResponse:
    """Disconnect a live store/payout provider and scrub its stored credentials."""
    try:
        prov = LiveProviderName(provider.strip().lower())
    except ValueError:
        return JSONResponse(
            status_code=422,
            content={"status": "review_draft", "error": f"Unknown provider '{provider}'."},
            headers=_NO_STORE,
        )
    if prov == LiveProviderName.SHOPIFY:
        secret_store.delete_secret("SHOPIFY_ADMIN_TOKEN")
        secret_store.delete_secret("SHOPIFY_CLIENT_ID")
        secret_store.delete_secret("SHOPIFY_CLIENT_SECRET")
        secret_store.delete_config_value("SHOPIFY_SHOP_DOMAIN")
        secret_store.delete_config_value("SHOPIFY_API_VERSION")
    elif prov == LiveProviderName.RAZORPAY:
        secret_store.delete_secret("RAZORPAY_KEY_ID")
        secret_store.delete_secret("RAZORPAY_KEY_SECRET")
    elif prov == LiveProviderName.SHIPROCKET:
        secret_store.delete_secret("SHIPROCKET_PASSWORD")
        secret_store.delete_config_value("SHIPROCKET_EMAIL")
    return JSONResponse(
        status_code=200,
        content={
            "status": "disconnected",
            "provider": prov.value,
            "sync_status": _build_sync_status().model_dump(mode="json"),
        },
        headers=_NO_STORE,
    )


@router.post("/api/v1/live-sync/test/{provider}")
def test_live_sync_provider_endpoint(provider: str) -> JSONResponse:
    """Test live connectivity to Shopify, Razorpay, or Shiprocket."""
    try:
        prov = LiveProviderName(provider.strip().lower())
    except ValueError:
        return JSONResponse(
            status_code=422,
            content={"status": "review_draft", "error": f"Unknown provider '{provider}'."},
            headers=_NO_STORE,
        )
    dotenv = secret_store.load_dotenv()
    if prov == LiveProviderName.SHOPIFY:
        shop_domain = secret_store.get_setting("SHOPIFY_SHOP_DOMAIN", "", dotenv).strip()
        api_ver = secret_store.get_setting("SHOPIFY_API_VERSION", "2026-07", dotenv).strip() or "2026-07"
        if not shop_domain:
            return _safe_response(
                LiveSyncTestResponse(
                    safe_end_state=SafeEndState.NEEDS_REVIEW,
                    provider=prov,
                    connected=False,
                    plain_english_message="Connect your Shopify store in Setup first.",
                )
            )
        ok, shop_name, msg = get_shopify_client().test_connection(
            shop_domain=shop_domain, api_version=api_ver
        )
        return _safe_response(
            LiveSyncTestResponse(
                safe_end_state=SafeEndState.AUTO_VERIFIED if ok else SafeEndState.NEEDS_REVIEW,
                provider=prov,
                connected=ok,
                account_label=shop_name,
                plain_english_message=msg,
            )
        )
    if prov == LiveProviderName.RAZORPAY:
        ok, msg = get_razorpay_client().test_connection()
        return _safe_response(
            LiveSyncTestResponse(
                safe_end_state=SafeEndState.AUTO_VERIFIED if ok else SafeEndState.NEEDS_REVIEW,
                provider=prov,
                connected=ok,
                plain_english_message=msg,
            )
        )
    ok, msg = get_shiprocket_client().test_connection()
    return _safe_response(
        LiveSyncTestResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED if ok else SafeEndState.NEEDS_REVIEW,
            provider=prov,
            connected=ok,
            plain_english_message=msg,
        )
    )


@router.post("/api/v1/live-sync/shopify/pull-catalog")
def pull_shopify_catalog_live_endpoint(
    payload: LiveShopifyCatalogPullRequest,
) -> JSONResponse:
    """Pull live Shopify catalog via Admin GraphQL 2026-07+ and run GST 2.0 + HSN audit."""
    dotenv = secret_store.load_dotenv()
    shop_domain = (
        payload.shop_domain.strip()
        or secret_store.get_setting("SHOPIFY_SHOP_DOMAIN", "", dotenv).strip()
    )
    api_ver = (
        payload.api_version.strip()
        or secret_store.get_setting("SHOPIFY_API_VERSION", "2026-07", dotenv).strip()
        or "2026-07"
    )
    if not shop_domain:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
                "error": "Enter and save your Shopify store domain first.",
            },
            headers=_NO_STORE,
        )
    # The saved sign-in belongs to the saved store. Never send it to another one.
    connected_store = secret_store.get_setting("SHOPIFY_SHOP_DOMAIN", "", dotenv).strip().lower()
    if connected_store and shop_domain.lower() != connected_store:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
                "error": (
                    f"Lemon is connected to {connected_store}. To read {shop_domain}, connect "
                    "that store first."
                ),
            },
            headers=_NO_STORE,
        )
    raw_catalog, prod_count, col_count, err = get_shopify_client().fetch_catalog(
        shop_domain=shop_domain,
        api_version=api_ver,
        tax_mode=payload.tax_mode,
    )
    if err or not raw_catalog:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
                "error": err or "Could not pull Shopify catalog right now.",
            },
            headers=_NO_STORE,
        )

    store = get_workspace_store()
    profile = store.get_brand_profile()
    seller_state = payload.seller_state.strip() or profile.brand_state or "MH"
    tax_mode = (
        ShopifyTaxMode.MANUAL_OVERRIDES
        if payload.tax_mode == "manual_overrides"
        else ShopifyTaxMode.MANAGED_MODE
    )
    audit_req = ShopifyAuditRequest(
        shop_domain=shop_domain,
        api_version=api_ver,
        tax_mode=tax_mode,
        aato_inr=payload.aato_inr if payload.aato_inr > 0 else profile.prior_fy_turnover_inr,
        seller_state=seller_state,
        buyer_state=payload.buyer_state or "KA",
        catalog_json=raw_catalog,
    )
    audit = audit_shopify_catalog(audit_req)
    snapshots: list[ShopifyVariantSnapshot] = []
    snapshots, _, _ = parse_shopify_catalog_json(raw_catalog)
    sku_overrides = store.get_sku_hsn_override_map()
    audit = attach_shopify_hsn_suggestions(
        audit, snapshots, sku_hsn_overrides=sku_overrides
    )
    store.record_audit_event(
        entity_type="live_sync",
        entity_id="shopify",
        action="shopify_catalog_pulled",
        actor="founder",
        detail=f"Pulled {prod_count} Shopify product(s) & {col_count} collection(s) live from {shop_domain}.",
    )
    return JSONResponse(
        status_code=200,
        content={
            "status": "pulled",
            "shop_domain": shop_domain,
            "api_version": api_ver,
            "products_pulled": prod_count,
            "collections_pulled": col_count,
            "catalog_json": raw_catalog,
            "audit": audit.model_dump(mode="json"),
        },
        headers=_NO_STORE,
    )


@router.post("/api/v1/live-sync/sync-month")
def live_sync_month_endpoint(payload: LiveSyncMonthRequest) -> JSONResponse:
    """1-click live monthly sync: pulls Shopify orders, Shiprocket shipments, and Razorpay payouts."""
    store = get_workspace_store()
    profile = store.get_brand_profile(company_id=payload.company_id)
    seller_state = payload.seller_state.strip() or profile.brand_state or "MH"
    dotenv = secret_store.load_dotenv()

    try:
        norm_period = (
            normalize_return_period(payload.return_period)
            if payload.return_period.strip()
            else default_return_period()
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={"status": "review_draft", "error": str(exc)},
            headers=_NO_STORE,
        )

    default_start, default_end = _period_date_bounds(norm_period)
    start_dt = payload.start_date or default_start
    end_dt = payload.end_date or default_end
    if end_dt < start_dt:
        return JSONResponse(
            status_code=422,
            content={"status": "review_draft", "error": "End date cannot be before start date."},
            headers=_NO_STORE,
        )

    requested = (
        set(payload.providers)
        if payload.providers
        else {LiveProviderName.SHOPIFY, LiveProviderName.RAZORPAY, LiveProviderName.SHIPROCKET}
    )

    outcomes: list[LiveSyncProviderOutcome] = []
    warnings: list[str] = []
    orders: list[ShopifyOrder] = []
    shipments: list[ShiprocketShipment] = []
    settlements: list[RazorpaySettlement] = []

    # 1. Shopify Orders
    if LiveProviderName.SHOPIFY in requested:
        shop_domain = secret_store.get_setting("SHOPIFY_SHOP_DOMAIN", "", dotenv).strip()
        api_ver = secret_store.get_setting("SHOPIFY_API_VERSION", "2026-07", dotenv).strip() or "2026-07"
        client = get_shopify_client()
        if not shop_domain or not client.configured:
            outcomes.append(
                LiveSyncProviderOutcome(
                    provider=LiveProviderName.SHOPIFY,
                    status="skipped_not_connected",
                    detail="Shopify is not connected yet.",
                )
            )
        elif client.offline_mode:
            outcomes.append(
                LiveSyncProviderOutcome(
                    provider=LiveProviderName.SHOPIFY,
                    status="offline_blocked",
                    detail="Offline mode is enabled — Shopify live pull paused safely.",
                )
            )
            warnings.append("Shopify live pull paused because offline mode is enabled.")
        else:
            nodes, err = client.fetch_orders(
                shop_domain=shop_domain,
                api_version=api_ver,
                start_date=start_dt,
                end_date=end_dt,
            )
            if err:
                outcomes.append(
                    LiveSyncProviderOutcome(
                        provider=LiveProviderName.SHOPIFY,
                        status="failed",
                        detail=err,
                    )
                )
                warnings.append(f"Shopify: {err}")
            else:
                pulled = parse_shopify_graphql_orders(nodes)
                # Older orders come along when they changed, for example by a refund. Keep those
                # Lemon knows. An unknown one would open an old month with a single order in it.
                saved_keys = store.productivity.saved_sales_order_keys(
                    company_id=payload.company_id
                )
                orders = [
                    order
                    for order in pulled
                    if not order.order_date_valid
                    or order.order_date >= start_dt
                    or normalize_order_id(order.order_id).strip().upper() in saved_keys
                ]
                outcomes.append(
                    LiveSyncProviderOutcome(
                        provider=LiveProviderName.SHOPIFY,
                        status="synced",
                        records_fetched=len(orders),
                        detail=f"Pulled {len(orders)} order(s) from {shop_domain}.",
                    )
                )

    # 2. Razorpay Settlements
    if LiveProviderName.RAZORPAY in requested:
        rzp = get_razorpay_client()
        if not rzp.configured:
            outcomes.append(
                LiveSyncProviderOutcome(
                    provider=LiveProviderName.RAZORPAY,
                    status="skipped_not_connected",
                    detail="Razorpay is not connected yet.",
                )
            )
        elif rzp.offline_mode:
            outcomes.append(
                LiveSyncProviderOutcome(
                    provider=LiveProviderName.RAZORPAY,
                    status="offline_blocked",
                    detail="Offline mode is enabled — Razorpay live pull paused safely.",
                )
            )
            warnings.append("Razorpay live pull paused because offline mode is enabled.")
        else:
            rzp_months = _iter_year_months(start_dt, end_dt)
            combined_items: list[dict[str, object]] = []
            seen_rzp_keys: set[tuple[str, str, str]] = set()
            rzp_err = ""
            for r_year, r_month in rzp_months:
                raw_rzp, err = rzp.fetch_recon_month(year=r_year, month=r_month)
                if err:
                    rzp_err = err
                    break
                batch = raw_rzp.get("items") if isinstance(raw_rzp, dict) else []
                if isinstance(batch, list):
                    for item in batch:
                        if not isinstance(item, dict):
                            continue
                        dedup_key = (
                            str(item.get("entity_id") or ""),
                            str(item.get("settlement_id") or ""),
                            str(item.get("order_id") or ""),
                        )
                        if dedup_key != ("", "", "") and dedup_key in seen_rzp_keys:
                            continue
                        seen_rzp_keys.add(dedup_key)
                        combined_items.append(item)
            if rzp_err:
                outcomes.append(
                    LiveSyncProviderOutcome(
                        provider=LiveProviderName.RAZORPAY,
                        status="failed",
                        detail=rzp_err,
                    )
                )
                warnings.append(f"Razorpay: {rzp_err}")
            else:
                settlements = parse_razorpay_recon_api_payload(
                    {"entity": "collection", "count": len(combined_items), "items": combined_items}
                )
                outcomes.append(
                    LiveSyncProviderOutcome(
                        provider=LiveProviderName.RAZORPAY,
                        status="synced",
                        records_fetched=len(settlements),
                        detail=f"Pulled {len(settlements)} settlement row(s) from Razorpay.",
                    )
                )

    # 3. Shiprocket Shipments & COD
    if LiveProviderName.SHIPROCKET in requested:
        sr = get_shiprocket_client()
        if not sr.configured:
            outcomes.append(
                LiveSyncProviderOutcome(
                    provider=LiveProviderName.SHIPROCKET,
                    status="skipped_not_connected",
                    detail="Shiprocket is not connected yet.",
                )
            )
        elif sr.offline_mode:
            outcomes.append(
                LiveSyncProviderOutcome(
                    provider=LiveProviderName.SHIPROCKET,
                    status="offline_blocked",
                    detail="Offline mode is enabled — Shiprocket live pull paused safely.",
                )
            )
            warnings.append("Shiprocket live pull paused because offline mode is enabled.")
        else:
            raw_sr, err = sr.fetch_orders(start_date=start_dt, end_date=end_dt)
            if err:
                outcomes.append(
                    LiveSyncProviderOutcome(
                        provider=LiveProviderName.SHIPROCKET,
                        status="failed",
                        detail=err,
                    )
                )
                warnings.append(f"Shiprocket: {err}")
            else:
                shipments = parse_shiprocket_api_orders(raw_sr)
                unconfirmed_cod = sum(
                    1
                    for s in shipments
                    if s.payment_mode.value == "cod"
                    and s.cod_amount > 0
                    and s.cod_remitted_amount == 0
                    and not s.remittance_utr.strip()
                )
                if unconfirmed_cod > 0:
                    warnings.append(
                        f"Shiprocket's live API did not return COD payout details for {unconfirmed_cod} COD order(s). "
                        "Previously saved CSV remittances are preserved; upload your Shiprocket COD Remittance CSV if already paid."
                    )
                outcomes.append(
                    LiveSyncProviderOutcome(
                        provider=LiveProviderName.SHIPROCKET,
                        status="synced",
                        records_fetched=len(shipments),
                        detail=f"Pulled {len(shipments)} shipment(s) from Shiprocket.",
                    )
                )

    any_synced = any(o.status == "synced" for o in outcomes)
    any_failed = any(o.status in {"failed", "offline_blocked"} for o in outcomes)

    if not any_synced:
        resp = LiveSyncMonthResponse(
            safe_end_state=SafeEndState.NEEDS_REVIEW,
            return_period=norm_period,
            start_date=start_dt,
            end_date=end_dt,
            providers=tuple(outcomes),
            warnings=tuple(warnings),
            plain_english_summary=(
                warnings[0]
                if warnings
                else "Connect Shopify, Razorpay, or Shiprocket in Setup first to sync live."
            ),
        )
        return _safe_response(resp)

    if not orders and not shipments and not settlements:
        resp = LiveSyncMonthResponse(
            safe_end_state=SafeEndState.AUTO_VERIFIED if not any_failed else SafeEndState.NEEDS_REVIEW,
            return_period=norm_period,
            start_date=start_dt,
            end_date=end_dt,
            providers=tuple(outcomes),
            warnings=tuple(warnings),
            plain_english_summary=(
                f"Checked live accounts for {start_dt.isoformat()} to {end_dt.isoformat()} — no new orders or payouts were found."
            ),
        )
        return _safe_response(resp)

    try:
        primary_period, affected_periods, _orders_merged, summaries = (
            store.merge_sales_orders_and_reconcile(
                orders=orders,
                shipments=shipments,
                settlements=settlements,
                seller_state=seller_state,
                recon_date=default_today_ist(),
                explicit_return_period=norm_period,
                company_id=payload.company_id,
                actor="live_sync",
                replace_old_months=payload.replace_old_months,
            )
        )
    except OldMonthWouldBeReplacedError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error_code": exc.error_code,
                "months": exc.months,
                "error": str(exc),
            },
            headers=_NO_STORE,
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
            headers=_NO_STORE,
        )

    summary = summaries.get(primary_period)
    if summary is not None and summary.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
        final_state = SafeEndState.HARD_INTEGRITY_BLOCK
    elif any_failed or (summary is not None and summary.safe_end_state == SafeEndState.NEEDS_REVIEW):
        final_state = SafeEndState.NEEDS_REVIEW
    else:
        final_state = SafeEndState.AUTO_VERIFIED

    parts = []
    if orders:
        parts.append(f"{len(orders)} Shopify order(s)")
    if shipments:
        parts.append(f"{len(shipments)} Shiprocket shipment(s)")
    if settlements:
        parts.append(f"{len(settlements)} Razorpay payout row(s)")
    summary_text = f"Synced {', '.join(parts)} live and updated your books."
    if warnings:
        summary_text += f" Note: {warnings[0]}"

    for outcome in outcomes:
        if outcome.status == "synced":
            store.record_audit_event(
                entity_type="live_sync",
                entity_id=outcome.provider.value,
                action="live_provider_synced",
                actor="founder",
                detail=outcome.detail,
                company_id=payload.company_id,
            )
    store.record_audit_event(
        entity_type="live_sync",
        entity_id="sync_month",
        action="live_month_synced",
        actor="founder",
        detail=summary_text,
        company_id=payload.company_id,
    )

    resp = LiveSyncMonthResponse(
        safe_end_state=final_state,
        return_period=primary_period,
        start_date=start_dt,
        end_date=end_dt,
        providers=tuple(outcomes),
        orders_pulled=len(orders),
        shipments_pulled=len(shipments),
        settlements_pulled=len(settlements),
        affected_periods=tuple(affected_periods),
        summary=summary,
        warnings=tuple(warnings),
        plain_english_summary=summary_text,
    )
    return _safe_response(resp)
