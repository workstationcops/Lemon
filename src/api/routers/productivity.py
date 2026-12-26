"""Domain FastAPI router: external GST invoice apps, Smart Vendor Memory, batch reminders & 5-day deadline nudges.

Pure deterministic router: zero HTTP/AI client imports and zero floats.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from src.api.deps import _safe_response, get_workspace_store
from src.engine.deadline_nudges import build_deadline_nudges
from src.engine.vendor_reminders import build_batch_vendor_reminders
from src.ingest.external_invoices_csv import parse_external_invoices_csv
from src.schema import (
    DeadlineNudgeDismissRequest,
    ExternalInvoiceImportRequest,
    ExternalInvoiceImportResult,
    ReconciliationException,
    SafeEndState,
    TriageBucket,
    VendorMemoryMatchResponse,
    VendorMemoryUpsertRequest,
    VendorNudgeLogBatchRequest,
    default_today_ist,
)

router = APIRouter()
ZERO = Decimal("0.00")
HUNDRED = Decimal("100")
PAISE = Decimal("0.01")


def _err_422(message: str) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "status": "review_draft",
            "safe_end_state": SafeEndState.NEEDS_REVIEW.value,
            "error": message,
        },
    )


# ---------------------------------------------------------------------------
# External GST Invoice App Files (Unicommerce, EasyEcom, Shopify Invoice Apps)
# ---------------------------------------------------------------------------


@router.post("/api/v1/workspace/sales/external-invoices")
def import_external_invoices_endpoint(
    payload: ExternalInvoiceImportRequest,
) -> JSONResponse:
    """Parse external GST invoice register CSV, persist mappings, and re-reconcile sales months."""
    try:
        parsed = parse_external_invoices_csv(
            payload.csv_text,
            source_app=payload.source_app,
            filename=payload.filename,
        )
    except ValueError as exc:
        ex = ReconciliationException(
            source="external_invoices_api",
            code="INVALID_EXTERNAL_INVOICE_CSV",
            severity=SafeEndState.HARD_INTEGRITY_BLOCK,
            bucket=TriageBucket.A,
            amount_diff=ZERO,
            narration=str(exc),
        )
        return _safe_response(
            ExternalInvoiceImportResult(
                safe_end_state=SafeEndState.HARD_INTEGRITY_BLOCK,
                exceptions=(ex,),
                plain_english_summary=str(exc),
            )
        )

    if parsed.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK or not payload.save_to_workspace:
        return _safe_response(parsed)

    store = get_workspace_store()
    saved_count, affected_periods = store.upsert_sales_invoice_mappings(
        parsed.mappings,
        company_id=payload.company_id,
        actor="founder",
    )
    if affected_periods:
        store.recalculate_sales_months(
            affected_periods,
            company_id=payload.company_id,
            actor="external_invoices",
        )

    # Calculate exact match coverage against saved Shopify orders
    order_keys_saved = store.productivity.saved_sales_order_keys(company_id=payload.company_id)
    imported_keys = {m.order_key.strip().upper() for m in parsed.mappings}
    matched_count = len(imported_keys & order_keys_saved)
    unmatched_count = len(imported_keys - order_keys_saved)
    all_mappings_map = store.get_sales_invoice_mapping_map(company_id=payload.company_id)
    total_saved_orders = len(order_keys_saved)
    if total_saved_orders > 0:
        covered_orders = len(order_keys_saved & set(all_mappings_map.keys()))
        coverage_pct = (
            Decimal(covered_orders) * HUNDRED / Decimal(total_saved_orders)
        ).quantize(PAISE, rounding=ROUND_HALF_UP)
    else:
        coverage_pct = HUNDRED if saved_count > 0 else ZERO

    warnings = list(parsed.warnings)
    if unmatched_count > 0 and total_saved_orders > 0:
        warnings.append(
            f"{unmatched_count} invoice row(s) did not match a saved Shopify order yet — they are stored and will auto-apply once those orders are uploaded."
        )

    summary = (
        f"Saved {saved_count} invoice number(s) from {parsed.detected_app.value.replace('_', ' ')}."
    )
    if matched_count > 0:
        summary += f" Matched {matched_count} order(s) ({coverage_pct}% coverage across saved orders) and updated your GST return."
    elif saved_count > 0:
        summary += " They will automatically apply when you upload or sync your Shopify orders."
    if parsed.exceptions:
        first = parsed.exceptions[0].narration.split(": ", 1)[-1]
        noun = "needs" if len(parsed.exceptions) == 1 else "need"
        summary += f" {len(parsed.exceptions)} {noun} a look: {first}"

    result = parsed.model_copy(
        update={
            "mappings_saved": saved_count,
            "matched_orders_count": matched_count,
            "unmatched_orders_count": unmatched_count,
            "total_orders_in_affected_months": total_saved_orders,
            "match_coverage_pct": coverage_pct,
            "affected_periods": tuple(affected_periods),
            "warnings": tuple(warnings),
            "plain_english_summary": summary,
        }
    )
    return _safe_response(result)


@router.get("/api/v1/workspace/sales/external-invoices")
def list_external_invoices_endpoint(
    company_id: str | None = None,
    limit: int = 200,
) -> JSONResponse:
    store = get_workspace_store()
    mappings = store.list_sales_invoice_mappings(company_id=company_id, limit=limit)
    return JSONResponse(
        status_code=200,
        content={
            "count": len(mappings),
            "mappings": [m.model_dump(mode="json") for m in mappings],
        },
    )


@router.delete("/api/v1/workspace/sales/external-invoices")
def delete_external_invoices_endpoint(
    source_app: str = "",
    company_id: str | None = None,
) -> JSONResponse:
    store = get_workspace_store()
    deleted, affected = store.delete_sales_invoice_mappings(
        source_app=source_app, company_id=company_id, actor="founder"
    )
    if affected:
        store.recalculate_sales_months(affected, company_id=company_id, actor="external_invoices")
    return JSONResponse(
        status_code=200,
        content={
            "status": "deleted",
            "deleted_count": deleted,
            "affected_periods": affected,
        },
    )


# ---------------------------------------------------------------------------
# Smart Vendor Memory
# ---------------------------------------------------------------------------


@router.get("/api/v1/workspace/vendor-memory")
def list_vendor_memory_endpoint(
    company_id: str | None = None,
    q: str = "",
) -> JSONResponse:
    store = get_workspace_store()
    items = store.list_vendor_memory(company_id=company_id, query=q)
    return JSONResponse(
        status_code=200,
        content={
            "count": len(items),
            "items": [item.model_dump(mode="json") for item in items],
        },
    )


@router.get("/api/v1/workspace/vendor-memory/match")
def match_vendor_memory_endpoint(
    vendor_name: str = "",
    vendor_gstin: str = "",
    company_id: str | None = None,
) -> JSONResponse:
    store = get_workspace_store()
    mem, reason = store.match_vendor_memory(
        vendor_name=vendor_name,
        vendor_gstin=vendor_gstin,
        company_id=company_id,
    )
    resp = VendorMemoryMatchResponse(
        matched=mem is not None,
        match_reason=reason,
        memory=mem,
    )
    return JSONResponse(status_code=200, content=resp.model_dump(mode="json"))


@router.post("/api/v1/workspace/vendor-memory")
def upsert_vendor_memory_endpoint(
    payload: VendorMemoryUpsertRequest,
) -> JSONResponse:
    store = get_workspace_store()
    try:
        rec = store.upsert_vendor_memory(payload, source="manual", actor="founder")
    except ValueError as exc:
        return _err_422(str(exc))
    return JSONResponse(
        status_code=200,
        content={"status": "saved", "item": rec.model_dump(mode="json")},
    )


@router.delete("/api/v1/workspace/vendor-memory/{memory_id}")
def delete_vendor_memory_endpoint(
    memory_id: str,
    company_id: str | None = None,
) -> JSONResponse:
    store = get_workspace_store()
    deleted = store.delete_vendor_memory(memory_id, company_id=company_id, actor="founder")
    if not deleted:
        return JSONResponse(
            status_code=404,
            content={"status": "not_found", "error": f"Vendor rule '{memory_id}' was not found."},
        )
    return JSONResponse(
        status_code=200,
        content={"status": "deleted", "memory_id": memory_id},
    )


# ---------------------------------------------------------------------------
# Batch Vendor Reminders (WhatsApp + Email Nudge Tracking)
# ---------------------------------------------------------------------------


def _build_reminders_for(
    *,
    company_id: str | None = None,
    return_period: str = "",
    as_of: date | None = None,
) -> dict[str, object]:
    store = get_workspace_store()
    ws = store.get_workspace_state(company_id=company_id)
    g2b_months = store.list_gstr2b_months(company_id=ws.active_company_id)
    if return_period.strip():
        g2b_months = [m for m in g2b_months if m.return_period == return_period.strip()]
    logs = store.list_vendor_nudge_logs(
        company_id=ws.active_company_id,
        return_period=return_period.strip(),
    )
    resp = build_batch_vendor_reminders(
        g2b_months,
        logs,
        brand_name=ws.brand_profile.brand_name,
        brand_gstin=ws.brand_profile.brand_gstin,
        as_of=as_of or default_today_ist(),
    )
    return resp.model_dump(mode="json")


@router.get("/api/v1/workspace/reminders/vendors")
def get_batch_vendor_reminders_endpoint(
    company_id: str | None = None,
    return_period: str = "",
    as_of: date | None = None,
) -> JSONResponse:
    """Return supplier-grouped GSTR-2B reminders with WhatsApp/Email nudge history."""
    try:
        body = _build_reminders_for(
            company_id=company_id,
            return_period=return_period,
            as_of=as_of,
        )
    except ValueError as exc:
        return _err_422(str(exc))
    return JSONResponse(status_code=200, content=body)


@router.post("/api/v1/workspace/reminders/vendors/log")
def log_vendor_nudges_endpoint(payload: VendorNudgeLogBatchRequest) -> JSONResponse:
    """Record 1 or more supplier nudges on WhatsApp or Email and return refreshed reminders."""
    store = get_workspace_store()
    try:
        logged = store.record_vendor_nudges(
            payload.items,
            company_id=payload.company_id,
            actor="founder",
        )
        reminders = _build_reminders_for(company_id=payload.company_id)
    except ValueError as exc:
        return _err_422(str(exc))
    return JSONResponse(
        status_code=200,
        content={
            "status": "logged",
            "logged_count": len(logged),
            "logged": [r.model_dump(mode="json") for r in logged],
            "reminders": reminders,
        },
    )


@router.delete("/api/v1/workspace/reminders/vendors/{nudge_id}")
def delete_vendor_nudge_log_endpoint(
    nudge_id: str,
    company_id: str | None = None,
) -> JSONResponse:
    store = get_workspace_store()
    deleted = store.delete_vendor_nudge_log(nudge_id, company_id=company_id)
    if not deleted:
        return JSONResponse(
            status_code=404,
            content={"status": "not_found", "error": f"Nudge record '{nudge_id}' was not found."},
        )
    return JSONResponse(
        status_code=200,
        content={
            "status": "deleted",
            "nudge_id": nudge_id,
            "reminders": _build_reminders_for(company_id=company_id),
        },
    )


# ---------------------------------------------------------------------------
# Proactive Local Deadline Nudges (5 Days Before 7th, 11th, 14th & 20th)
# ---------------------------------------------------------------------------


@router.get("/api/v1/workspace/reminders/deadlines")
def get_deadline_nudges_endpoint(
    company_id: str | None = None,
    as_of: date | None = None,
    window_days: int = 5,
) -> JSONResponse:
    """Return active gentle local deadline nudges within 5 days before 7th, 11th, 14th, and 20th."""
    store = get_workspace_store()
    ws = store.get_workspace_state(company_id=company_id)
    cid = ws.active_company_id
    dismissals = store.list_deadline_nudge_dismissals(company_id=cid)
    sales_months = store.list_sales_months(company_id=cid)
    g2b_months = store.list_gstr2b_months(company_id=cid)
    tds_entries = [
        entry
        for entry in store.tds.list_all_tds(company_id=cid)
        if entry.total_tds_payable_inr > ZERO
    ]
    vendor_mems = store.list_vendor_memory(company_id=cid)
    has_tds_activity = bool(tds_entries) or any(m.tds_applicable for m in vendor_mems)
    tds_by_period: dict[str, Decimal] = {}
    for entry in tds_entries:
        tds_by_period[entry.return_period] = (
            tds_by_period.get(entry.return_period, ZERO) + entry.total_tds_payable_inr
        )
    resp = build_deadline_nudges(
        ws,
        as_of=as_of or default_today_ist(),
        window_days=window_days,
        dismissed_map=dismissals,
        has_tds_activity=has_tds_activity,
        sales_months=sales_months,
        gstr2b_months=g2b_months,
        tds_by_period=tds_by_period,
    )
    return JSONResponse(status_code=200, content=resp.model_dump(mode="json"))


@router.post("/api/v1/workspace/reminders/deadlines/{nudge_key}/dismiss")
def dismiss_deadline_nudge_endpoint(
    nudge_key: str,
    payload: DeadlineNudgeDismissRequest,
) -> JSONResponse:
    """Snooze (1 day) or mark done for this month on a local deadline reminder."""
    store = get_workspace_store()
    try:
        until_iso = store.dismiss_deadline_nudge(
            nudge_key,
            mode=payload.mode,
            as_of=payload.as_of_date or default_today_ist(),
            company_id=payload.company_id,
        )
    except ValueError as exc:
        return _err_422(str(exc))
    return JSONResponse(
        status_code=200,
        content={
            "status": "dismissed",
            "nudge_key": nudge_key,
            "mode": payload.mode,
            "dismissed_until": until_iso,
        },
    )
