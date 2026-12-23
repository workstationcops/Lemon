"""Domain FastAPI router: tds endpoints."""
from __future__ import annotations


from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response


from src.engine.tds import (
    calculate_tds,
    check_meta_ads_and_tds,
    normalize_indian_fy,
    normalize_tds_quarter,
)
from src.export.tds_register import build_tds_register_export
from src.schema import (
    SafeEndState,
    TDSCheckRequest,
    TDSRegisterCreateRequest,
)



from src.api.deps import (
    get_workspace_store,
    _safe_response,
)

router = APIRouter()


@router.post("/api/v1/tds/meta-check")
def check_tds_meta_endpoint(payload: TDSCheckRequest) -> JSONResponse:
    return _safe_response(check_meta_ads_and_tds(payload))


@router.post("/api/v1/tds/calculate")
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


@router.post("/api/v1/tds/register/entries")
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


@router.get("/api/v1/tds/register/entries")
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


@router.get("/api/v1/tds/register/vendor-totals")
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


@router.delete("/api/v1/tds/register/entries/{entry_id}")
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


@router.get("/api/v1/tds/export/challan-281")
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


@router.get("/api/v1/tds/export/form-26q")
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
    if format in {"form_140_csv", "140_csv"}:
        return Response(
            content=result.form_140_csv,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="form_140_{fy_slug}_{q_slug}.csv"'
                )
            },
        )
    if format in {"form_144_csv", "144_csv"}:
        return Response(
            content=result.form_144_csv,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="form_144_{fy_slug}_{q_slug}.csv"'
                )
            },
        )
    return _tds_validation_error(
        ValueError(
            "Unsupported form-26q format; use 'csv', 'json', '27q_csv', "
            "'form_140_csv', or 'form_144_csv'."
        )
    )


@router.get("/api/v1/tds/export/form-140")
def export_tds_form_140_endpoint(
    company_id: str | None = None,
    financial_year: str = "",
    quarter: str = "",
    format: str = "csv",
) -> Response:
    """Export Income-tax Act 2025 quarterly TDS statement working CSV (Form 140)."""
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
    result = build_tds_register_export(cid, fy, entries, totals, quarter=q_label)
    fy_slug = fy or "all"
    q_slug = q_label or "all"
    if format in {"csv", "form_140_csv", "140_csv"}:
        return Response(
            content=result.form_140_csv,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="form_140_{fy_slug}_{q_slug}.csv"'
                )
            },
        )
    if format == "json":
        return JSONResponse(
            status_code=200, content=result.model_dump(mode="json")
        )
    return _tds_validation_error(
        ValueError("Unsupported form-140 format; use 'csv', 'form_140_csv', or 'json'.")
    )


@router.get("/api/v1/tds/export/form-144")
def export_tds_form_144_endpoint(
    company_id: str | None = None,
    financial_year: str = "",
    quarter: str = "",
    format: str = "csv",
) -> Response:
    """Export Income-tax Act 2025 non-resident quarterly TDS statement CSV (Form 144)."""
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
    result = build_tds_register_export(cid, fy, entries, totals, quarter=q_label)
    fy_slug = fy or "all"
    q_slug = q_label or "all"
    if format in {"csv", "form_144_csv", "144_csv"}:
        return Response(
            content=result.form_144_csv,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="form_144_{fy_slug}_{q_slug}.csv"'
                )
            },
        )
    if format == "json":
        return JSONResponse(
            status_code=200, content=result.model_dump(mode="json")
        )
    return _tds_validation_error(
        ValueError("Unsupported form-144 format; use 'csv', 'form_144_csv', or 'json'.")
    )
