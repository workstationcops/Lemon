"""Domain FastAPI router: workspace endpoints."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any

from fastapi import APIRouter, Body, File, Form, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import ValidationError

from src.api.security import (
    CSRF_HEADER_NAME,
    get_csrf_token,
    inject_csrf_meta,
)

from src import secrets as secret_store
from src.ai.gstr2b_decisions import attach_gstr2b_near_match_suggestions
from src.api.chat_facts import founder_inbox_for, month_page_state
from src.db.auto_backups import BackupFailedError, list_auto_backups
from src.db.backup_crypto import (
    BackupPasswordError,
    is_protected_backup,
    open_protected_backup,
    protect_backup,
)
from src.db.filing_repo import OldMonthWouldBeReplacedError
from src.db.gstr2b_check import act_on_gstr2b_near_match
from src.db.migrations import normalize_return_period
from src.db.sample_company import SAMPLE_FX_RATE, sample_brand_profile
from src.engine.gst import FIVE_CRORE_INR, GST_RATE_SLABS_PCT, _q, _q_fx
from src.engine.gstr2b import reconcile_gstr2b
from src.engine.monthly_dashboard import build_monthly_dashboard
from src.engine.reading_record import reading_record
from src.engine.reconcile_sales import reconcile_d2c_sales
from src.engine.same_question import answer_named
from src.ingest.excel_xlsx import (
    ExcelParseError,
    MAX_XLSX_BYTES,
    is_legacy_xls_filename,
    is_xlsx_filename,
    spreadsheet_bytes_to_csv,
)
from src.ingest.gstr2b_json import (
    MAX_GSTR2B_BYTES,
    load_sample_gstr2b_json,
    parse_gstr2b_json,
)
from src.ingest.purchase_bills import (
    ALLOWED_UPLOAD_MIMES,
)
from src.ingest.razorpay_csv import read_razorpay_settlements
from src.ingest.sales_files import SalesFileError
from src.ingest.shiprocket_csv import read_shiprocket_shipments
from src.ingest.shopify_csv import read_shopify_orders
from src.schema import (
    AutonomyMode,
    BackupDownloadRequest,
    BrandProfileUpdateRequest,
    CompanyCreateRequest,
    CompanyGSTINCreateRequest,
    CompanyRulesRequest,
    GSTR2BNearMatchActionRequest,
    default_today_ist,
    GSTR2BDocument,
    GSTR2BReconRequest,
    GSTR2BReconResult,
    SKUHsnOverrideUpsertRequest,
    SafeEndState,
    SameAnswerRequest,
    SalesOrderFixRequest,
    SalesProductsUpdateRequest,
    SalesReconRequest,
    SecretUpdateRequest,
    WorkspaceBillApproveRequest,
    WorkspaceBillSaveRequest,
    WorkspaceBulkApproveBillsRequest,
    WorkspaceConfirmRequest,
)



from src.api.deps import (
    STATIC_DIR,
    SAMPLE_DIR,
    FEATURE_LIST_PATH,
    HARNESS_REPORT_PATH,
    get_browser_agent,
    get_workspace_store,
    _build_initial_sample_drafts,
)

from src.api.routers.bills import _bill_upload_error, look_up_rupee_rate, with_live_rupee_rate
from src.api.routers.live_sync import forget_business_logins, saved_business_logins
from src.schemas.bills import SUPPORTED_FOREIGN_CURRENCIES


router = APIRouter()


def _is_confirmed(payload: Any) -> bool:
    """Accept only an explicit JSON boolean true (never strings, numbers or missing)."""
    if not isinstance(payload, dict):
        return False
    try:
        return WorkspaceConfirmRequest.model_validate(payload).confirm is True
    except ValidationError:
        return False


def _not_confirmed_response(action: str) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
            "error": f"Please confirm {action} first. Nothing was changed.",
        },
    )


@router.get("/", include_in_schema=False)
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


@router.get("/api/v1/security/csrf")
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


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "lemon-d2c-os"}


@router.get("/api/v1/workspace/secrets/status")
def workspace_secrets_status_endpoint() -> JSONResponse:
    """Return masked secret-status metadata; never returns raw secret values."""
    entries = secret_store.list_secret_statuses()
    return JSONResponse(
        status_code=200,
        content={
            "keyring_available": secret_store.is_keyring_available(),
            "keyring_backend": secret_store.get_keyring_backend_name(),
            "config_path": str(secret_store.resolve_user_config_path()),
            "secrets": [
                {
                    "key": entry.key,
                    "configured": entry.configured,
                    "source": entry.source,
                    "masked_preview": entry.masked_preview,
                    "retired": entry.retired,
                }
                for entry in entries
            ],
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/api/v1/workspace/secrets")
def workspace_secrets_save_endpoint(payload: SecretUpdateRequest) -> JSONResponse:
    """Store one allowlisted secret locally via keyring or out-of-repo config fallback."""
    clean_key = payload.key.strip()
    if clean_key not in secret_store.MANAGED_SECRET_KEYS | secret_store.RETIRED_KEY_NAMES:
        return _bill_upload_error(f"Unsupported secret key '{clean_key}'.")
    try:
        result = secret_store.set_secret(clean_key, payload.value)
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(
        status_code=200,
        content={
            "status": "saved",
            "key": result.key,
            "backend": result.backend,
            "stored_in_keyring": result.stored_in_keyring,
            "configured": True,
            "masked_preview": result.masked_preview,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.delete("/api/v1/workspace/secrets/{key}")
def workspace_secrets_delete_endpoint(key: str) -> JSONResponse:
    """Delete one allowlisted secret from local keyring/config storage."""
    clean_key = key.strip()
    if clean_key not in secret_store.MANAGED_SECRET_KEYS | secret_store.RETIRED_KEY_NAMES:
        return _bill_upload_error(f"Unsupported secret key '{clean_key}'.")
    removed = secret_store.delete_secret(clean_key)
    return JSONResponse(
        status_code=200,
        content={
            "status": "deleted",
            "key": clean_key,
            "removed": removed,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/api/v1/status")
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


@router.get("/api/v1/demo/sample-month")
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


@router.get("/api/v1/workspace/state")
def get_workspace_state_endpoint(
    company_id: str | None = None,
    return_period: str | None = None,
) -> JSONResponse:
    """Return complete persisted SQLite workspace state, optionally scoped by company and return_period."""
    try:
        store = get_workspace_store()
        if return_period:
            ws = month_page_state(store, company_id=company_id, return_period=return_period)
        else:
            ws = store.get_workspace_state(company_id=company_id)
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(status_code=200, content=ws.model_dump(mode="json"))


@router.get("/api/v1/workspace/companies")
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


@router.post("/api/v1/workspace/companies")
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


@router.post("/api/v1/workspace/companies/{company_id}/activate")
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


@router.post("/api/v1/workspace/companies/{company_id}/gstins")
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


@router.post("/api/v1/workspace/companies/{company_id}/gstins/{gstin_id}/activate")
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


@router.post("/api/v1/workspace/backup")
def backup_workspace_endpoint(
    format: str = "zip",
    payload: Annotated[BackupDownloadRequest | None, Body()] = None,
) -> Response:
    """Create a verified SQLite online backup ZIP, or an encrypted backup when a password is given."""
    store = get_workspace_store()
    zip_bytes, meta = store.create_backup_zip()
    password = payload.password.get_secret_value() if payload is not None else ""
    out_bytes = zip_bytes
    filename = str(meta["filename"])
    media_type = "application/zip"
    if password:
        try:
            out_bytes = protect_backup(zip_bytes, password)
        except ValueError as exc:
            return _bill_upload_error(str(exc))
        filename = (
            filename[:-4] + ".lemonbak" if filename.endswith(".zip") else filename + ".lemonbak"
        )
        media_type = "application/octet-stream"
    out_sha256 = hashlib.sha256(out_bytes).hexdigest()
    if format.strip().lower() == "json":
        return JSONResponse(
            status_code=200,
            content={
                **meta,
                "filename": filename,
                "zip_sha256": out_sha256,
                "encrypted": bool(password),
                "zip_base64": base64.b64encode(out_bytes).decode("ascii"),
            },
        )
    return Response(
        content=out_bytes,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Lemon-Backup-SHA256": out_sha256,
            "X-Lemon-DB-SHA256": str(meta["db_sha256"]),
            "X-Lemon-Schema-Version": str(meta["schema_version"]),
            "X-Lemon-Encrypted": "true" if password else "false",
        },
    )


@router.post("/api/v1/workspace/restore")
async def restore_workspace_endpoint(
    file: Annotated[UploadFile | None, File()] = None,
    expected_sha256: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
) -> JSONResponse:
    """Restore SQLite workspace atomically from a verified backup ZIP or encrypted .lemonbak."""
    if file is None:
        return JSONResponse(
            status_code=404,
            content={"status": "not_found", "error": "No backup file was uploaded."},
        )
    raw_bytes = await file.read()
    restore_bytes = raw_bytes
    restore_expected_sha = expected_sha256
    if is_protected_backup(raw_bytes):
        if not password:
            return JSONResponse(
                status_code=422,
                content={
                    "status": "review_draft",
                    "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
                    "needs_password": True,
                    "error": (
                        "This backup is password-protected. Enter its password to restore it. "
                        "Nothing was changed."
                    ),
                },
            )
        try:
            restore_bytes = open_protected_backup(raw_bytes, password)
        except BackupPasswordError as exc:
            return JSONResponse(
                status_code=422,
                content={
                    "status": "review_draft",
                    "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
                    "needs_password": True,
                    "error": str(exc),
                },
            )
        except ValueError as exc:
            message = str(exc)
            if "nothing was changed" not in message.lower():
                message = f"{message} Nothing was changed."
            return JSONResponse(
                status_code=422,
                content={
                    "status": "review_draft",
                    "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
                    "needs_password": True,
                    "error": message,
                },
            )
        expected_norm = expected_sha256.strip().lower()
        if expected_norm and expected_norm not in {
            hashlib.sha256(raw_bytes).hexdigest(),
            hashlib.sha256(restore_bytes).hexdigest(),
        }:
            return _bill_upload_error(
                "Backup SHA-256 mismatch — backup file may be corrupted or tampered. "
                "Nothing was changed."
            )
        restore_expected_sha = ""
    store = get_workspace_store()
    try:
        report = store.restore_from_backup_zip(
            restore_bytes,
            expected_sha256=restore_expected_sha,
        )
    except (ValueError, OSError) as exc:
        return _bill_upload_error(str(exc))
    ws = store.get_workspace_state()
    return JSONResponse(
        status_code=200,
        content={
            **report,
            "workspace": ws.model_dump(mode="json"),
        },
    )


@router.get("/api/v1/workspace/backups")
def list_auto_backups_endpoint() -> JSONResponse:
    """List restorable automatic backups, newest first, in plain English."""
    store = get_workspace_store()
    backups = list_auto_backups(store.db_path)
    return JSONResponse(
        status_code=200,
        content={
            "backups": [
                {
                    "name": backup.name,
                    "reason_code": backup.reason,
                    "reason": backup.reason_label,
                    "created_at": backup.created_at.isoformat(),
                    "size_bytes": backup.size_bytes,
                }
                for backup in backups
            ]
        },
    )


@router.post("/api/v1/workspace/backups/{name}/restore")
def restore_auto_backup_endpoint(
    name: str,
    payload: Annotated[Any, Body()] = None,
) -> JSONResponse:
    """Restore one listed automatic backup after confirmation and a pre_restore snapshot."""
    if not _is_confirmed(payload):
        return _not_confirmed_response("restoring that backup")
    store = get_workspace_store()
    try:
        ws = store.restore_auto_backup(name)
    except LookupError as exc:
        return JSONResponse(
            status_code=404,
            content={"status": "not_found", "error": str(exc)},
        )
    except (ValueError, BackupFailedError) as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(
        status_code=200,
        content={
            "status": "restored",
            "workspace": ws.model_dump(mode="json"),
        },
    )


@router.post("/api/v1/workspace/profile")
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


@router.post("/api/v1/workspace/seed-sample")
def seed_sample_workspace_endpoint() -> JSONResponse:
    """Load the sample brand into its own separate sample company, leaving real books untouched."""
    store = get_workspace_store()
    brand_profile = sample_brand_profile()
    recon_dt = date(2026, 12, 14)

    shopify_csv = (SAMPLE_DIR / "shopify_orders.csv").read_text(encoding="utf-8")
    shiprocket_csv = (SAMPLE_DIR / "shiprocket_shipments.csv").read_text(encoding="utf-8")
    razorpay_csv = (SAMPLE_DIR / "razorpay_settlements.csv").read_text(encoding="utf-8")

    orders = read_shopify_orders(shopify_csv)
    shipments = read_shiprocket_shipments(shiprocket_csv)
    settlements = read_razorpay_settlements(razorpay_csv)
    sales_summary = reconcile_d2c_sales(
        orders=orders,
        shipments=shipments,
        settlements=settlements,
        seller_state=brand_profile.brand_state,
        recon_date=recon_dt,
    )

    # The sample keeps its own made-up rate, so its figures are the same on every screen.
    drafts = [
        draft.model_copy(update={"fx_rate_source": SAMPLE_FX_RATE})
        if draft.fx_rate_source
        else draft
        for draft in _build_initial_sample_drafts(brand_gstin=brand_profile.brand_gstin)
    ]
    gstr2b_json = load_sample_gstr2b_json()

    try:
        ws = store.seed_sample_workspace(
            brand_profile=brand_profile,
            bills=drafts,
            sales_summary=sales_summary,
            orders=orders,
            shipments=shipments,
            settlements=settlements,
            sales_recon_date=recon_dt,
            gstr2b_json=gstr2b_json,
            booking_date=recon_dt,
        )
    except (ValueError, BackupFailedError) as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(status_code=200, content=ws.model_dump(mode="json"))


@router.post("/api/v1/workspace/leave-sample")
def leave_sample_workspace_endpoint() -> JSONResponse:
    """Return to the real business with all of its books intact; delete nothing."""
    store = get_workspace_store()
    try:
        ws = store.leave_sample_workspace()
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(status_code=200, content=ws.model_dump(mode="json"))


@router.get("/api/v1/workspace/reset-preview")
def reset_preview_endpoint() -> JSONResponse:
    """List exactly what a reset would remove before the founder confirms."""
    store = get_workspace_store()
    try:
        preview = store.reset_preview()
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(status_code=200, content=preview)


@router.post("/api/v1/workspace/reset")
def reset_workspace_endpoint(payload: Annotated[Any, Body()] = None) -> JSONResponse:
    """Snapshot first, then clear only the active company's books; needs explicit confirmation."""
    if not _is_confirmed(payload):
        return _not_confirmed_response("resetting this company's saved books")
    store = get_workspace_store()
    try:
        ws = store.reset_workspace()
    except (ValueError, BackupFailedError) as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(status_code=200, content=ws.model_dump(mode="json"))


def _everything_signed_in() -> list[str]:
    websites = ["websites used by Lemon"] if get_browser_agent().has_sign_ins() else []
    return [*saved_business_logins(), *websites]


@router.get("/api/v1/workspace/erase-preview")
def erase_preview_endpoint() -> JSONResponse:
    """List exactly what erasing everything would remove before the founder confirms."""
    preview = get_workspace_store().erase_preview()
    preview["logins"] = _everything_signed_in()
    return JSONResponse(status_code=200, content=preview)


@router.post("/api/v1/workspace/erase")
def erase_everything_endpoint(payload: Annotated[Any, Body()] = None) -> JSONResponse:
    """Snapshot first, then erase every company and its logins; needs explicit confirmation."""
    if not _is_confirmed(payload):
        return _not_confirmed_response("erasing everything in Lemon")
    store = get_workspace_store()
    agent = get_browser_agent()
    task = agent.current()
    if task is not None:
        agent.stop(task.task_id)  # before the books, so its answer is not added to the new ones
    try:
        backup_name = store.erase_everything()
    except BackupFailedError as exc:
        return _bill_upload_error(str(exc))
    # The books are already erased here, so a login that will not delete is reported, not raised.
    # Gemini, Datalab, and Composio Gmail sign-in stay connected on purpose.
    with contextlib.suppress(OSError):
        agent.forget()
    with contextlib.suppress(OSError, ValueError):
        forget_business_logins()
    return JSONResponse(
        status_code=200,
        content={
            "status": "erased",
            "backup_name": backup_name,
            "still_connected": _everything_signed_in(),
        },
    )


@router.post("/api/v1/workspace/sample-entries/remove")
def remove_sample_entries_endpoint(
    payload: Annotated[Any, Body()] = None,
) -> JSONResponse:
    """Remove only known sample rows mixed into a real company, keeping founder rows."""
    if not _is_confirmed(payload):
        return _not_confirmed_response("removing the sample entries")
    store = get_workspace_store()
    try:
        ws = store.remove_sample_entries()
    except (ValueError, BackupFailedError) as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(status_code=200, content=ws.model_dump(mode="json"))


@router.post("/api/v1/workspace/bills/save")
def save_workspace_bill_endpoint(payload: WorkspaceBillSaveRequest) -> JSONResponse:
    """Save or update a purchase bill draft in SQLite after deterministic verification."""
    store = get_workspace_store()
    draft_with_fx = with_live_rupee_rate(payload.draft)
    try:
        bill_res, ws = store.save_purchase_bill(
            draft_with_fx,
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


@router.post("/api/v1/files/spreadsheet-to-csv")
async def convert_spreadsheet_to_csv_endpoint(
    file: Annotated[UploadFile, File()],
    sheet_name: Annotated[str, Form()] = "",
) -> JSONResponse:
    """Convert an Excel workbook, or text a bank named .xls, into clean UTF-8 CSV text."""
    filename = (file.filename or "sheet.xlsx").strip()
    if not (is_xlsx_filename(filename) or is_legacy_xls_filename(filename)):
        return _bill_upload_error(
            f"Unsupported spreadsheet '{filename}'. Upload an .xlsx Excel file."
        )
    raw_bytes = await file.read(MAX_XLSX_BYTES + 1)
    if not raw_bytes:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error_code": "EMPTY_FILE",
                "error": "This Excel file is empty. Export it again and upload the new file.",
            },
        )
    if len(raw_bytes) > MAX_XLSX_BYTES:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error_code": "FILE_TOO_LARGE",
                "error": "This Excel file is larger than 15 MB. Export one month at a time as CSV.",
            },
        )
    try:
        converted = spreadsheet_bytes_to_csv(raw_bytes, sheet_name=sheet_name or None)
    except ExcelParseError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error_code": exc.code,
                "error": str(exc),
            },
        )
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "filename": filename,
            "sheet_name": converted.sheet_name,
            "sheet_names": list(converted.sheet_names),
            "sheet_count": len(converted.sheet_names),
            "row_count": converted.row_count,
            "col_count": converted.col_count,
            "csv_text": converted.csv_text,
        },
    )


@router.post("/api/v1/workspace/bills/approve-clean")
def approve_clean_bills_endpoint(
    payload: Annotated[WorkspaceBulkApproveBillsRequest | None, Body()] = None,
) -> JSONResponse:
    """Bulk-approve only clean, safe pending bills in one atomic transaction."""
    req = payload if payload is not None else WorkspaceBulkApproveBillsRequest()
    try:
        approved_ids, skipped, ws = get_workspace_store().approve_clean_bills(
            bill_ids=req.bill_ids,
            company_id=req.company_id,
            actor="founder",
        )
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "approved_count": len(approved_ids),
            "skipped_count": len(skipped),
            "approved_bill_ids": approved_ids,
            "skipped": skipped,
            "workspace": ws.model_dump(mode="json"),
        },
    )


@router.get("/api/v1/workspace/reading-record")
def get_reading_record_endpoint(company_id: str | None = None) -> JSONResponse:
    """How often Lemon read a bill right, and which details the founder corrected."""
    try:
        record = reading_record(get_workspace_store().get_saved_drafts(company_id=company_id))
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(status_code=200, content=record.model_dump(mode="json"))


@router.get("/api/v1/workspace/bills/{bill_id}/history")
def get_workspace_bill_history_endpoint(
    bill_id: str,
    company_id: str | None = None,
    limit: int = 50,
) -> JSONResponse:
    """Return newest-first plain-English edit and approval history for one bill."""
    try:
        events = get_workspace_store().list_bill_history(
            bill_id,
            company_id=company_id,
            limit=limit,
        )
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    if events is None:
        return JSONResponse(
            status_code=404,
            content={"status": "not_found", "error": f"Bill '{bill_id}' was not found."},
        )
    return JSONResponse(
        status_code=200,
        content={
            "bill_id": bill_id.strip(),
            "count": len(events),
            "events": [ev.model_dump(mode="json") for ev in events],
        },
    )


@router.post("/api/v1/workspace/bills/cleanup-invalid")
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


@router.get("/api/v1/workspace/bills/{bill_id}/document")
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


@router.delete("/api/v1/workspace/bills/{bill_id}")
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


@router.post("/api/v1/workspace/bills/{bill_id}/undo")
def undo_workspace_bill_endpoint(bill_id: str) -> JSONResponse:
    """Take a booked bill out of the books and back to To-Do."""
    result, ws = get_workspace_store().undo_booked_bill(bill_id)
    if result is None:
        return JSONResponse(
            status_code=404,
            content={"status": "not_found", "error": f"Bill '{bill_id}' was not found."},
        )
    return JSONResponse(
        status_code=200,
        content={
            "status": "undone",
            "safe_end_state": result.safe_end_state.value,
            "bill": result.model_dump(mode="json"),
            "workspace": ws.model_dump(mode="json"),
        },
    )


@router.post("/api/v1/workspace/rules")
def set_company_rules_endpoint(payload: CompanyRulesRequest) -> JSONResponse:
    """Choose Autopilot or Strict review, and which exchange rate dollar bills use."""
    store = get_workspace_store()
    store.automation.set_company_rules(
        autonomy_mode=payload.autonomy_mode,
        fx_rule=payload.fx_rule,
        company_id=payload.company_id,
    )
    if payload.autonomy_mode is AutonomyMode.AUTOPILOT:
        store.bills.finish_waiting_bills(company_id=payload.company_id)
    ws = store.get_workspace_state(company_id=payload.company_id)
    return JSONResponse(status_code=200, content=ws.model_dump(mode="json"))


@router.get("/api/v1/shopify/last-check")
def last_catalog_check_endpoint() -> dict[str, Any]:
    """The product tax check of the last Shopify product file that was added."""
    return {"check": get_workspace_store().automation.last_catalog_check()}


@router.post("/api/v1/workspace/bills/{bill_id}/approve")
def approve_workspace_bill_endpoint(
    bill_id: str, payload: WorkspaceBillApproveRequest
) -> JSONResponse:
    """Edit and verify/approve a saved bill in SQLite, enforcing all non-bypassable tax guards."""
    store = get_workspace_store()
    target_id = bill_id.strip()
    existing = next(
        (draft for draft in store.get_saved_drafts() if draft.bill_id == target_id),
        None,
    )
    if existing is not None:
        effective_currency = (
            (payload.currency if payload.currency is not None else existing.currency)
            or "INR"
        ).strip().upper()
        currency_changed = effective_currency != (existing.currency or "INR").strip().upper()
        date_changed = (
            not payload.clear_invoice_date
            and payload.invoice_date is not None
            and payload.invoice_date != existing.invoice_date
        )
        fx_untouched = (
            payload.fx_rate is None
            or _q_fx(payload.fx_rate) == _q_fx(existing.fx_rate)
        )
        rupees_untouched = (
            (
                payload.taxable_value is None
                or _q(payload.taxable_value) == _q(existing.taxable_value)
            )
            and (
                payload.total_amount is None
                or _q(payload.total_amount) == _q(existing.total_amount)
            )
        )
        if (
            date_changed
            and fx_untouched
            and effective_currency not in {"", "INR"}
            and effective_currency in SUPPORTED_FOREIGN_CURRENCIES
            and (
                payload.usd_amount
                if payload.usd_amount is not None
                else existing.usd_amount
            )
            > Decimal("0.00")
            and payload.invoice_date is not None
        ):
            quote = look_up_rupee_rate(payload.invoice_date, effective_currency)
            if quote.is_live_reference and quote.rate > Decimal("0.00"):
                eff_usd = (
                    payload.usd_amount
                    if payload.usd_amount is not None
                    else existing.usd_amount
                )
                recomputed = _q(eff_usd * quote.rate)
                date_updates: dict[str, Any] = {
                    "fx_rate": quote.rate,
                    "fx_rate_source": quote.source_label,
                    "fx_rate_date": quote.effective_date,
                }
                if rupees_untouched:
                    date_updates["taxable_value"] = recomputed
                    date_updates["total_amount"] = recomputed
                payload = payload.model_copy(update=date_updates)
        elif payload.fx_rate is None or payload.fx_rate <= Decimal("0.00"):
            candidate_updates: dict[str, Any] = {"founder_approved": payload.founder_approved}
            if payload.currency is not None:
                candidate_updates["currency"] = payload.currency.strip().upper()
            if payload.clear_invoice_date:
                candidate_updates["invoice_date"] = None
            elif payload.invoice_date is not None:
                candidate_updates["invoice_date"] = payload.invoice_date
            if payload.usd_amount is not None:
                candidate_updates["usd_amount"] = payload.usd_amount
            if payload.fx_rate_source is not None:
                candidate_updates["fx_rate_source"] = payload.fx_rate_source
            if currency_changed or payload.fx_rate is not None:
                # The saved rate is another currency's, or the founder took it out.
                candidate_updates |= {
                    "fx_rate": Decimal("0.00"),
                    "fx_rate_source": "",
                    "fx_rate_date": None,
                }
            candidate = existing.model_copy(update=candidate_updates)
            fx_candidate = with_live_rupee_rate(candidate)
            if fx_candidate is not candidate:
                payload_updates: dict[str, Any] = {
                    "fx_rate": fx_candidate.fx_rate,
                    "fx_rate_source": fx_candidate.fx_rate_source,
                    "fx_rate_date": fx_candidate.fx_rate_date,
                }
                if not payload.taxable_value:
                    payload_updates["taxable_value"] = fx_candidate.taxable_value
                if not payload.total_amount:
                    payload_updates["total_amount"] = fx_candidate.total_amount
                payload = payload.model_copy(update=payload_updates)
    try:
        bill_res, ws, err = store.approve_or_update_bill(target_id, payload)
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


@router.post("/api/v1/workspace/bills/same-answer")
def same_answer_endpoint(payload: SameAnswerRequest) -> JSONResponse:
    """Give one answer to every named bill that still asks this very question."""
    cards = {
        str(card.action_payload.get("bill_id", "")): card
        for card in founder_inbox_for(get_workspace_store()).items
        if card.action_payload.get("question_key") == payload.question_key
    }
    booked: list[str] = []
    left: list[str] = []
    for bill_id in dict.fromkeys(payload.bill_ids):
        card = cards.get(bill_id)
        body = answer_named(card, payload.answer) if card is not None else None
        if body is None:
            left.append(bill_id)
            continue
        answered = approve_workspace_bill_endpoint(
            bill_id, WorkspaceBillApproveRequest.model_validate(body)
        )
        (booked if answered.status_code == 200 else left).append(bill_id)
    return JSONResponse(
        status_code=200,
        content={
            "status": "ok",
            "safe_end_state": (
                SafeEndState.NEEDS_REVIEW if left else SafeEndState.AUTO_VERIFIED
            ).value,
            "booked_bill_ids": booked,
            "left_bill_ids": left,
        },
    )


@router.get("/api/v1/fx/usd-inr")
def lookup_usd_inr_endpoint(
    as_of: date | None = None, currency: str = "USD"
) -> JSONResponse:
    """Return CGST Rule 34(2) compliant historical/reference currency-to-INR exchange rate."""
    cur = (currency or "USD").strip().upper() or "USD"
    quote = look_up_rupee_rate(as_of, cur)
    return JSONResponse(
        status_code=200,
        content={
            "currency": cur,
            "rate": str(quote.rate),
            "requested_date": quote.requested_date.isoformat(),
            "effective_date": quote.effective_date.isoformat(),
            "source_label": quote.source_label,
            "is_live_reference": quote.is_live_reference,
            "legal_basis": quote.legal_basis,
        },
    )


@router.post("/api/v1/workspace/bills/{bill_id}/refresh-fx")
def refresh_bill_fx_endpoint(bill_id: str) -> JSONResponse:
    """Populate a foreign bill with the Rule 34(2) exchange rate for its Time of Supply date without auto-approving."""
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
    currency = (existing.currency or "INR").strip().upper()
    if currency == "INR" or existing.usd_amount <= Decimal("0.00"):
        return _bill_upload_error("Only foreign currency bills require an exchange rate lookup.")
    if currency not in SUPPORTED_FOREIGN_CURRENCIES:
        return _bill_upload_error(
            "Could not look up the rate. Try again when you are online, or type it."
        )

    quote = look_up_rupee_rate(existing.invoice_date, currency)
    if not quote.is_live_reference or quote.rate <= Decimal("0.00"):
        return _bill_upload_error(
            "Could not look up the rate. Try again when you are online, or type it."
        )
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


@router.post("/api/v1/workspace/sales/save")
def save_workspace_sales_endpoint(payload: SalesReconRequest) -> JSONResponse:
    """Split Shopify orders by IST order month, merge by order number, and persist summary."""
    store = get_workspace_store()
    effective_recon_date = payload.recon_date or default_today_ist()
    try:
        normalize_return_period(payload.return_period)
        has_payout_file = bool(payload.shiprocket_csv.strip() or payload.razorpay_csv.strip())
        if (
            not payload.shopify_csv.strip()
            and has_payout_file
            and store.productivity.saved_sales_order_keys(company_id=payload.company_id)
        ):
            orders = []  # a courier or gateway file for orders that are already saved
        else:
            orders = read_shopify_orders(payload.shopify_csv)
        shipments = read_shiprocket_shipments(payload.shiprocket_csv)
        settlements = read_razorpay_settlements(payload.razorpay_csv)
    except SalesFileError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": "hard_integrity_block",
                "error": str(exc),
                "error_code": exc.code,
                "row": exc.row,
                "column": exc.column,
            },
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
    try:
        primary_period, affected_periods, orders_merged, summaries = (
            store.merge_sales_orders_and_reconcile(
                orders=orders,
                shipments=shipments,
                settlements=settlements,
                seller_state=payload.seller_state,
                recon_date=effective_recon_date,
                explicit_return_period=payload.return_period,
                company_id=payload.company_id,
                replace_old_months=payload.replace_old_months,
            )
        )
    except OldMonthWouldBeReplacedError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": "hard_integrity_block",
                "error_code": exc.error_code,
                "months": exc.months,
                "error": str(exc),
            },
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
    if primary_period not in summaries and summaries:
        # No new orders, so the month to show is the newest one the payouts belong to.
        primary_period = max(summaries, key=lambda p: (p[2:], p[:2]))
    summary = summaries.get(primary_period)
    if summary is None:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": "hard_integrity_block",
                "error": "No sales orders were saved for the uploaded files.",
            },
        )
    ws = store.get_workspace_state(
        company_id=payload.company_id,
        return_period=primary_period,
    )
    extra = {
        "affected_periods": affected_periods,
        "orders_merged_by_period": orders_merged,
        "return_period": primary_period,
        "summaries_by_period": {
            period: item.model_dump(mode="json")
            for period, item in summaries.items()
        },
    }
    if summary.safe_end_state == SafeEndState.AUTO_VERIFIED:
        return JSONResponse(
            status_code=200,
            content={
                "status": "auto_verified",
                "safe_end_state": summary.safe_end_state.value,
                "summary": summary.model_dump(mode="json"),
                "workspace": ws.model_dump(mode="json"),
                **extra,
            },
        )
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": summary.safe_end_state.value,
            "summary": summary.model_dump(mode="json"),
            "workspace": ws.model_dump(mode="json"),
            **extra,
        },
    )


@router.get("/api/v1/workspace/sales/order-fixes")
def list_sales_order_fixes_endpoint(company_id: str | None = None) -> JSONResponse:
    """List saved order fixes for this company."""
    store = get_workspace_store()
    try:
        fixes = store.list_sales_order_fixes(company_id=company_id)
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
        content={"status": "ok", "count": len(fixes), "fixes": fixes},
    )


@router.post("/api/v1/workspace/sales/order-fixes")
def save_sales_order_fixes_endpoint(payload: SalesOrderFixRequest) -> JSONResponse:
    """Validate and save order fixes, then recalculate affected months."""
    store = get_workspace_store()
    try:
        saved_count, affected_periods, summaries = store.save_sales_order_fixes(
            payload, actor="founder"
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
    return JSONResponse(
        status_code=200,
        content={
            "status": "saved",
            "saved_count": saved_count,
            "affected_periods": affected_periods,
            "summaries_by_period": {
                period: summary.model_dump(mode="json")
                for period, summary in summaries.items()
            },
        },
    )


@router.get("/api/v1/workspace/sales/orders")
def list_sales_orders_endpoint(
    return_period: str = "",
    order_ids: str = "",
    company_id: str | None = None,
) -> JSONResponse:
    """Return uploaded order facts and saved fixes for the To-Do form."""
    raw_ids = [part.strip() for part in order_ids.split(",") if part.strip()]
    if len(raw_ids) > 200:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
                "error": "Please ask for at most 200 orders at once.",
            },
        )
    store = get_workspace_store()
    try:
        orders = store.list_sales_orders_for_ui(
            return_period,
            raw_ids if raw_ids else None,
            company_id=company_id,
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
    return JSONResponse(status_code=200, content={"orders": orders})


@router.get("/api/v1/workspace/sales/products")
def list_sales_products_endpoint(
    return_period: str = "",
    company_id: str | None = None,
) -> JSONResponse:
    """List products sold in the uploaded months with HSN status and GST rate."""
    store = get_workspace_store()
    try:
        products = store.get_sales_products(
            return_period, company_id=company_id
        )
        profile = store.get_brand_profile(company_id=company_id)
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": str(exc),
            },
        )
    min_digits = (
        products[0].min_digits
        if products
        else (6 if profile.prior_fy_turnover_inr > FIVE_CRORE_INR else 4)
    )
    return JSONResponse(
        status_code=200,
        content={
            "products": [product.model_dump(mode="json") for product in products],
            "needs_code_count": sum(1 for product in products if product.needs_code),
            "min_digits": min_digits,
        },
    )


@router.post("/api/v1/workspace/sales/products")
def save_sales_products_endpoint(payload: SalesProductsUpdateRequest) -> JSONResponse:
    """Save product HSN overrides and recalculate months that contain those products."""
    store = get_workspace_store()
    prepared: list[tuple[str, str, str, Decimal | None]] = []
    for item in payload.items:
        product_key = " ".join(item.product_key.strip().upper().split())
        if not product_key:
            return JSONResponse(
                status_code=422,
                content={
                    "status": "review_draft",
                    "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                    "error": "A product needs a product name or SKU.",
                },
            )
        hsn_code = item.hsn_code.strip()
        if not (
            hsn_code.isascii()
            and hsn_code.isdigit()
            and len(hsn_code) in {4, 6, 8}
        ):
            return JSONResponse(
                status_code=422,
                content={
                    "status": "review_draft",
                    "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                    "error": (
                        f"Product '{item.product_key}': the tax code must be 4, 6 or 8 digits."
                    ),
                },
            )
        rate_fraction: Decimal | None = None
        if item.gst_rate_pct is not None:
            rate_pct = item.gst_rate_pct
            if rate_pct not in GST_RATE_SLABS_PCT:
                return JSONResponse(
                    status_code=422,
                    content={
                        "status": "review_draft",
                        "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                        "error": (
                            f"Product '{item.product_key}': {rate_pct}% is not a GST rate."
                        ),
                    },
                )
            rate_fraction = (rate_pct / Decimal("100")).quantize(
                Decimal("0.0001"), rounding=ROUND_HALF_UP
            )
        prepared.append(
            (product_key, hsn_code, item.title.strip(), rate_fraction)
        )
    try:
        for product_key, hsn_code, title, rate_fraction in prepared:
            store.upsert_sku_hsn_override(
                SKUHsnOverrideUpsertRequest(
                    sku=product_key,
                    hsn_code=hsn_code,
                    description=title,
                    custom_gst_rate=rate_fraction,
                    company_id=payload.company_id,
                ),
                actor="founder",
            )
        period_keys = [entry[0] for entry in prepared]
        periods = store.periods_containing_products(
            period_keys, company_id=payload.company_id
        )
        summaries = (
            store.recalculate_sales_months(
                periods, company_id=payload.company_id, actor="founder"
            )
            if periods
            else {}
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
    return JSONResponse(
        status_code=200,
        content={
            "status": "saved",
            "saved_count": len(prepared),
            "affected_periods": list(summaries.keys()),
        },
    )


def _gst_credit_file_problem(doc: GSTR2BDocument, recon: GSTR2BReconResult) -> str:
    """Say in plain words why a GST credit file cannot be used; empty when it can."""
    download_again = "Download the JSON file of the month from the GST portal and add it again."
    for problem in recon.exceptions:
        if (
            problem.severity != SafeEndState.HARD_INTEGRITY_BLOCK
            or problem.code == "BOOK_BILL_HARD_BLOCKED"
        ):
            continue
        if problem.code == "RECIPIENT_GSTIN_MISMATCH":
            return problem.narration
        if problem.code in {"INVALID_BRAND_STATE", "INVALID_BRAND_GSTIN"}:
            return f"{problem.narration} Correct it in Setup first."
        return f"Lemon cannot use this GST credit file (GSTR-2B). {download_again}"
    if not normalize_return_period(doc.return_period):
        return f"This GST credit file (GSTR-2B) does not say its month. {download_again}"
    return ""


@router.post("/api/v1/workspace/gstr2b/save")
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
    file_problem = _gst_credit_file_problem(doc, recon)
    if file_problem:
        # A file that cannot be used never replaces the good one that is already saved.
        unchanged = store.get_workspace_state(company_id=payload.company_id)
        return JSONResponse(
            status_code=422,
            content={
                "status": "review_draft",
                "safe_end_state": SafeEndState.HARD_INTEGRITY_BLOCK.value,
                "error": file_problem,
                "recon": recon.model_dump(mode="json"),
                "workspace": unchanged.model_dump(mode="json"),
            },
        )
    recon = attach_gstr2b_near_match_suggestions(recon)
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


@router.post("/api/v1/workspace/gstr2b/near-match/confirm")
def confirm_workspace_gstr2b_near_match_endpoint(
    payload: GSTR2BNearMatchActionRequest,
) -> JSONResponse:
    """Confirm a GSTR-2B typo near-match (links invoice number) or dismiss it cleanly."""
    store = get_workspace_store()
    try:
        outcome = act_on_gstr2b_near_match(
            store._db,
            store.bills,
            payload,
            actor="founder",
        )
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    ws = store.get_workspace_state(
        company_id=payload.company_id,
        return_period=normalize_return_period(payload.return_period) or None,
    )
    return JSONResponse(
        status_code=200,
        content={
            **outcome,
            "workspace": ws.model_dump(mode="json"),
        },
    )


@router.get("/api/v1/workspace/monthly-dashboard")
def monthly_dashboard_endpoint(
    company_id: str | None = None,
    return_period: str = "",
    limit: int = 12,
) -> JSONResponse:
    """Return 5-step Monthly Close progress and multi-month Cash Dashboard series."""
    from src.api.routers.filing import _compile_period_filing_context

    store = get_workspace_store()
    try:
        res = build_monthly_dashboard(
            store,
            compile_context_fn=_compile_period_filing_context,
            return_period=return_period,
            company_id=company_id,
            limit=max(1, min(int(limit), 24)),
        )
    except ValueError as exc:
        return _bill_upload_error(str(exc))
    return JSONResponse(status_code=200, content=res.model_dump(mode="json"))

