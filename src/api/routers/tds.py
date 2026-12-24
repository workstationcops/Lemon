"""Domain FastAPI router: tds endpoints."""
from __future__ import annotations


from datetime import date

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response

from src.engine.tds import (
    ONE_CRORE_INR,
    calculate_tds,
    check_meta_ads_and_tds,
    indian_fy_for_date,
    normalize_indian_fy,
    normalize_tds_quarter,
    summarize_vendor_threshold_row,
)
from src.export.tds_register import build_tds_register_export
from src.engine.tds_live import ca_checks
from src.engine.tds_saved_bills import tds_check_candidates, unlogged_bills, vendor_years
from src.schema import (
    EntityType,
    SafeEndState,
    TDSCheckRequest,
    TDSRegisterCreateRequest,
    default_return_period,
    default_today_ist,
)
from src.schemas.tds import (
    TDSOverviewResponse,
    TDSPrePayCheckRequest,
    TDSVendorOverviewRow,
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


@router.post("/api/v1/tds/pre-pay-check")
def pre_pay_tds_check_endpoint(payload: TDSPrePayCheckRequest) -> JSONResponse:
    """Check whether a prospective vendor payment approaches or crosses a legal TDS limit."""
    try:
        res = get_workspace_store().tds.preview_tds_pre_pay(payload)
    except ValueError as exc:
        return _tds_validation_error(exc)
    return JSONResponse(status_code=200, content=res.model_dump(mode="json"))


@router.get("/api/v1/tds/overview")
def tds_overview_endpoint(
    company_id: str | None = None,
    financial_year: str = "",
    quarter: str = "",
    return_period: str = "",
) -> JSONResponse:
    """Return FY vendor running totals, threshold warnings, bill candidates, and Challan 281."""
    store = get_workspace_store()
    try:
        profile = store.get_brand_profile(company_id=company_id)
        cid = (
            company_id.strip()
            if company_id and company_id.strip()
            else store.get_active_company_id()
        )
        today = default_today_ist()
        current_fy = indian_fy_for_date(today)
        ws = store.get_workspace_state(company_id=cid)
        all_saved_bills = [*ws.pending_bills, *ws.verified_bills]
        saved_fys = {
            indian_fy_for_date(bill.draft.invoice_date)
            for bill in all_saved_bills
            if bill.draft.invoice_date is not None
        }
        available_fys = sorted(
            {*store.tds.list_tds_available_fys(company_id=cid), *saved_fys}, reverse=True
        )
        requested_fy = normalize_indian_fy(financial_year)
        if requested_fy:
            fy = requested_fy
        elif available_fys and current_fy not in available_fys:
            fy = available_fys[0]
        else:
            fy = current_fy
        if current_fy not in available_fys:
            available_fys = [current_fy, *available_fys]
        q_label = normalize_tds_quarter(quarter)
        totals = store.list_tds_vendor_fy_totals(company_id=cid, financial_year=fy)
        entries = store.list_tds_entries(
            company_id=cid,
            financial_year=fy,
            quarter=q_label,
            return_period=return_period,
        )
        all_entries_for_fy = store.list_tds_entries(company_id=cid, financial_year=fy)
        bill_entries = store.tds.list_tds_from_bills(
            company_id=cid,
            financial_year=fy,
            quarter=q_label,
            return_period=return_period,
        )
        year_from_bills = (
            store.tds.list_tds_from_bills(company_id=cid, financial_year=fy)
            if q_label or return_period
            else bill_entries
        )
        export_res = build_tds_register_export(
            cid, fy, [*entries, *bill_entries], totals, quarter=q_label
        )
    except ValueError as exc:
        return _tds_validation_error(exc)

    current_period = default_return_period()
    if fy == current_fy:
        fy_as_of = today
    else:
        try:
            fy_as_of = date(int(fy[:4]) + 1, 3, 31)
        except ValueError:
            fy_as_of = today

    unlogged = unlogged_bills(
        all_saved_bills,
        all_entries_for_fy,
        vendor_memories=store.list_vendor_memory(company_id=cid),
        financial_year=fy,
    )
    vendor_rows: list[TDSVendorOverviewRow] = [
        summarize_vendor_threshold_row(
            year.summary,
            entity_type=profile.entity_type,
            prior_fy_turnover_inr=profile.prior_fy_turnover_inr,
            on_date=fy_as_of,
            current_month_spend_inr=year.month_spend_inr,
            largest_bill_inr=year.largest_bill_inr,
            unlogged_bill_count=year.unlogged_count,
            unlogged_taxable_inr=year.unlogged_inr,
        )
        for year in vendor_years(
            totals,
            all_entries_for_fy,
            # A bill that waits, was stopped or was taken out owes no TDS yet.
            [bill for bill in unlogged if bill.is_booked],
            company_id=cid,
            financial_year=fy,
            from_bills=year_from_bills,
            month_period=current_period if fy == current_fy else "",
        )
    ]
    level_order = {"crossed": 0, "approaching": 1, "safe": 2, "exempt": 3}
    vendor_rows.sort(
        key=lambda row: (
            level_order.get(row.warning_level, 9),
            -row.cumulative_taxable_inr,
            row.vendor_name.lower(),
        )
    )

    sole_prop_exempt = (
        profile.entity_type == EntityType.PROPRIETORSHIP
        and profile.prior_fy_turnover_inr <= ONE_CRORE_INR
    )

    overview = TDSOverviewResponse(
        company_id=cid,
        financial_year=fy,
        quarter=q_label,
        available_fys=tuple(dict.fromkeys(available_fys)),
        entity_type=profile.entity_type,
        prior_fy_turnover_inr=profile.prior_fy_turnover_inr,
        sole_prop_exempt=sole_prop_exempt,
        vendor_rows=tuple(vendor_rows),
        entries=tuple(entries),
        bill_entries=tuple(bill_entries),
        ca_checks=ca_checks(unlogged),
        challan_281_rows=export_res.challan_281_rows,
        candidate_bills=tds_check_candidates(unlogged),
        total_taxable_inr=export_res.total_taxable_inr,
        total_tds_payable_inr=export_res.total_tds_payable_inr,
        vendors_approaching_count=sum(
            1 for r in vendor_rows if r.warning_level == "approaching"
        ),
        vendors_crossed_count=sum(
            1 for r in vendor_rows if r.warning_level == "crossed"
        ),
        sec_206aa_count=export_res.sec_206aa_count,
        sec_195_review_count=export_res.sec_195_review_count,
    )
    return JSONResponse(status_code=200, content=overview.model_dump(mode="json"))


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
        entries = store.tds.list_all_tds(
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
        entries = store.tds.list_all_tds(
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
        entries = store.tds.list_all_tds(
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
        entries = store.tds.list_all_tds(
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
