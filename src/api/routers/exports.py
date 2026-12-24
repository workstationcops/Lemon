"""Domain FastAPI router: exports endpoints."""
from __future__ import annotations

import base64
import json
import re
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response


from src.db.migrations import normalize_return_period
from src.db.store import WorkspaceStore
from src.engine.gstr2b import month_year_label, reconcile_gstr2b
from src.engine.purchase_bills import (
    reconcile_purchase_bill_batch,
)
from src.engine.tds import (
    indian_fy_for_date,
    indian_quarter_for_date,
)
from src.engine.bank_month import read_month_bank_status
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
from src.export.month_books import MonthBooksError, month_sales_vouchers
from src.ingest.gstr2b_json import (
    MAX_GSTR2B_BYTES,
    load_sample_gstr2b_json,
    parse_gstr2b_json,
)
from src.schema import (
    CAAuditPackRequest,
    CAPackExportRequest,
    CAPackFormat,
    GSTR2BReconResult,
    default_return_period,
    default_today_ist,
    PurchaseBillDraft,
    ReconciliationException,
    SafeEndState,
    TriageBucket,
    UnifiedFilingPrepareRequest,
    Voucher,
)



from src.api.deps import (
    get_workspace_store,
    _build_approved_sample_drafts,
)

from src.api.routers.bills import _bill_upload_error
from src.api.routers.filing import (
    _compile_period_filing_context,
    _marketplace_sales,
    _sentence,
)

router = APIRouter()


def _gstr_artifact(
    export_format: CAPackFormat,
    recon: GSTR2BReconResult,
    *,
    brand_gstin: str,
    period: str,
    excluded_bill_notes: list[str],
) -> tuple[dict[str, Any] | None, str | None]:
    """Turn one GSTR-2B check into the CSV or the GSTR-3B summary download."""
    if recon.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
        reason = (
            recon.exceptions[0].narration
            if recon.exceptions
            else "GSTR-2B reconciliation hit a hard integrity block."
        )
        return None, f"Cannot export GSTR-2B/3B pack: {reason}"

    state = (SafeEndState.NEEDS_REVIEW if excluded_bill_notes else recon.safe_end_state).value
    if export_format == CAPackFormat.GSTR2B_CSV:
        return {
            "export_format": export_format.value,
            "filename": f"lemon_gstr2b_recon_{period}.csv",
            "mime_type": "text/csv",
            "vouchers_exported": len(recon.items),
            "balanced": True,
            "content": export_gstr2b_recon_csv(recon),
            "excluded_bill_notes": excluded_bill_notes,
            "warnings": excluded_bill_notes,
            "safe_end_state": state,
        }, None

    summary_obj = export_gstr3b_ca_summary_json(
        recon,
        brand_gstin=brand_gstin,
        return_period=period,
    )
    if excluded_bill_notes:
        summary_obj["excluded_bill_notes"] = list(excluded_bill_notes)
        summary_obj["warnings"] = list(
            dict.fromkeys([*summary_obj.get("warnings", []), *excluded_bill_notes])
        )
        summary_obj["safe_end_state"] = SafeEndState.NEEDS_REVIEW.value
    return {
        "export_format": export_format.value,
        "filename": f"lemon_gstr3b_ca_summary_{period}.json",
        "mime_type": "application/json",
        "vouchers_exported": len(recon.items),
        "balanced": True,
        "content": json.dumps(summary_obj, indent=2),
        "summary": summary_obj,
        "excluded_bill_notes": excluded_bill_notes,
        "warnings": excluded_bill_notes,
        "safe_end_state": state,
    }, None


def _saved_month_gstr_artifact(
    store: WorkspaceStore,
    export_format: CAPackFormat,
    *,
    brand_gstin: str,
    period: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """Use the chosen month's own GSTR-2B check, the one the return and the CA pack use."""
    try:
        ctx = _compile_period_filing_context(store, period, UnifiedFilingPrepareRequest())
    except ValueError as exc:
        return None, str(exc)
    credit_file = f"Your GST credit file (GSTR-2B) for {month_year_label(period)}"
    if ctx["gstr2b_replay_failed"]:
        return None, f"{credit_file} could not be read again. Upload it once more."
    recon = ctx["replayed_gstr2b_recon"]
    if recon is None:
        return None, f"{credit_file} is not uploaded yet. Upload it first."
    return _gstr_artifact(
        export_format,
        recon,
        brand_gstin=brand_gstin,
        period=period,
        excluded_bill_notes=list(ctx["excluded_bill_notes"]),
    )


def _saved_month_sales(store: WorkspaceStore, period: str, company_id: str) -> list[Voucher]:
    """The month's sales for Tally, the same entries as in the CA pack."""
    run = store.get_latest_sales_summary(return_period=period, company_id=company_id)
    credit_notes, _ = store.list_credit_notes_for_month(period, company_id=company_id)
    return month_sales_vouchers(
        period,
        sales_summary=run[0] if run is not None else None,
        credit_notes=credit_notes,
        marketplace_sales=_marketplace_sales(store, period, company_id),
    )


def _nothing_to_export_message(
    period: str, left_out: list[tuple[PurchaseBillDraft, str]]
) -> str:
    """Say why a month has no bill for Tally or Zoho. ``left_out`` is (bill, reason)."""
    month = month_year_label(period)
    dated = [item for item in left_out if item[0].invoice_date is not None]
    if not left_out:
        return f"No bills are saved for {month}."
    draft, reason = (dated or left_out)[0]
    start = (
        f"No bill for {month} can be exported yet."
        if dated
        else f"No bills are saved for {month}. One saved bill has no date."
    )
    return (
        f"{start} {draft.vendor_name.strip() or 'Unknown supplier'}, "
        f"invoice {draft.invoice_no.strip() or 'without a number'}: "
        f"{_sentence(reason)} Open To-Do to finish it."
    )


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
    saved_books: bool = False,
    company_id: str = "default",
    sales_vouchers: Sequence[Voucher] = (),
) -> tuple[dict[str, Any] | None, str | None]:
    """Build exact CA export payload or return a fail-closed error message."""
    if bills is None:
        active_bills = _build_approved_sample_drafts() if allow_sample_fallback else []
    else:
        active_bills = bills
    fallback_period = default_return_period()
    safe_period = (
        "".join(ch for ch in (return_period or fallback_period) if ch.isalnum())
        or fallback_period
    )
    candidate_bills = active_bills
    if export_format == CAPackFormat.TALLY_XML or (
        saved_books and export_format == CAPackFormat.ZOHO_CSV
    ):
        # A bill without a date stays, so that it is named as left out.
        candidate_bills = [
            bill
            for bill in active_bills
            if bill.invoice_date is None
            or default_return_period(bill.invoice_date) == safe_period
        ]
    initial_batch = reconcile_purchase_bill_batch(
        candidate_bills,
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=booking_date,
    )
    left_out: list[tuple[PurchaseBillDraft, str]] = []
    clean_drafts: list[PurchaseBillDraft] = []
    excluded_bill_notes: list[str] = []
    for draft, bill_result in zip(candidate_bills, initial_batch.bills, strict=True):
        if (
            bill_result.safe_end_state == SafeEndState.AUTO_VERIFIED
            and bill_result.posted_to_ledger
        ):
            clean_drafts.append(draft)
            continue
        hard_exc = next(
            (
                e
                for e in bill_result.exceptions
                if e.severity == SafeEndState.HARD_INTEGRITY_BLOCK
            ),
            None,
        )
        reason_exc = hard_exc or (
            bill_result.exceptions[0] if bill_result.exceptions else None
        )
        if reason_exc is not None:
            reason = f"{reason_exc.code} — {reason_exc.narration.strip()}"
        else:
            reason = (
                bill_result.plain_english_summary.strip()
                or "waiting for founder approval"
            )
        left_out.append(
            (
                draft,
                reason_exc.narration
                if reason_exc is not None
                else "It still needs your OK.",
            )
        )
        excluded_bill_notes.append(
            f"Bill {bill_result.bill_id or draft.bill_id} "
            f"({bill_result.vendor_name or draft.vendor_name or 'Supplier'}, "
            f"invoice {bill_result.invoice_no or draft.invoice_no or 'N/A'}) was left out "
            f"of this export: {reason}"
        )
    batch = reconcile_purchase_bill_batch(
        clean_drafts,
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=booking_date,
    )
    if batch.safe_end_state == SafeEndState.HARD_INTEGRITY_BLOCK:
        reason = (
            batch.exceptions[0].narration
            if batch.exceptions
            else "The verified purchase ledger has a hard integrity block."
        )
        return None, f"Cannot export CA pack while hard-blocked bills exist: {reason}"

    if (
        saved_books
        and not clean_drafts
        and not sales_vouchers
        and export_format in {CAPackFormat.TALLY_XML, CAPackFormat.ZOHO_CSV}
    ):
        return None, _nothing_to_export_message(safe_period, left_out)

    if export_format == CAPackFormat.TALLY_XML:
        vouchers = [*sales_vouchers, *batch.vouchers]
        xml_text = export_tally_prime_xml(
            vouchers,
            company_name=company_name,
            company_id=company_id,
            return_period=safe_period,
            bill_results=list(batch.bills),
            brand_gstin=brand_gstin,
        )
        return {
            "export_format": export_format.value,
            "filename": f"lemon_tally_vouchers_{safe_period}.xml",
            "mime_type": "application/xml",
            "vouchers_exported": len(vouchers),
            "balanced": True,
            "content": xml_text,
            "excluded_bill_notes": excluded_bill_notes,
            "warnings": excluded_bill_notes,
            "safe_end_state": (
                SafeEndState.NEEDS_REVIEW.value
                if excluded_bill_notes
                else SafeEndState.AUTO_VERIFIED.value
            ),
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
            "excluded_bill_notes": excluded_bill_notes,
            "warnings": excluded_bill_notes,
            "safe_end_state": (
                SafeEndState.NEEDS_REVIEW.value
                if excluded_bill_notes
                else SafeEndState.AUTO_VERIFIED.value
            ),
        }, None

    raw_2b = gstr2b_json.strip() or (load_sample_gstr2b_json() if allow_sample_fallback else "")
    if not raw_2b:
        return (
            None,
            "Upload your GSTR-2B JSON file from gst.gov.in first before you download the supplier credit check or the GSTR-3B summary.",
        )
    doc = parse_gstr2b_json(raw_2b)
    recon = reconcile_gstr2b(
        doc,
        list(batch.bills),
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=booking_date or default_today_ist(),
    )
    return _gstr_artifact(
        export_format,
        recon,
        brand_gstin=brand_gstin,
        period=safe_period,
        excluded_bill_notes=excluded_bill_notes,
    )


@router.post("/api/v1/export/ca-pack")
def export_ca_pack_endpoint(payload: CAPackExportRequest) -> JSONResponse:
    """Export balanced Tally Prime XML, Zoho Books CSV, GSTR-2B CSV, or GSTR-3B JSON."""
    if len(payload.gstr2b_json.encode("utf-8", errors="replace")) > MAX_GSTR2B_BYTES:
        return _bill_upload_error("GSTR-2B JSON exceeds 10 MB maximum limit.")
    if payload.use_workspace_books:
        try:
            period = normalize_return_period(payload.return_period)
        except ValueError:
            period = ""
        if not period:
            return _bill_upload_error("Choose a month first.")
        store = get_workspace_store()
        ws = store.get_workspace_state()
        real_bills = [b.draft for b in (*ws.verified_bills, *ws.pending_bills)]
        sales_vouchers: list[Voucher] = []
        if payload.export_format == CAPackFormat.TALLY_XML:
            try:
                sales_vouchers = _saved_month_sales(store, period, ws.active_company_id)
            except MonthBooksError as exc:
                return _bill_upload_error(exc.message)
        if not real_bills and not sales_vouchers:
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
                "Add your GST number in Setup, Your Business, first."
            )
        if (
            payload.export_format in {CAPackFormat.GSTR2B_CSV, CAPackFormat.GSTR3B_JSON}
            and not payload.gstr2b_json.strip()
        ):
            artifact, err = _saved_month_gstr_artifact(
                store, payload.export_format, brand_gstin=brand_gstin, period=period
            )
        else:
            artifact, err = _generate_ca_pack_artifact(
                export_format=payload.export_format,
                company_name=company_name,
                brand_state=brand_state,
                brand_gstin=brand_gstin,
                return_period=period,
                bills=real_bills,
                gstr2b_json=payload.gstr2b_json,
                booking_date=payload.booking_date,
                allow_sample_fallback=False,
                saved_books=True,
                company_id=ws.active_company_id,
                sales_vouchers=sales_vouchers,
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


@router.get("/api/v1/export/ca-pack/sample/{export_format}")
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
    eligible_bills = [
        b
        for b in ctx["eligible_bills"]
        if not b.return_period or b.return_period == period
    ]
    excluded_bill_notes = list(ctx["excluded_bill_notes"])

    initial_batch = reconcile_purchase_bill_batch(
        [b.draft for b in eligible_bills],
        brand_state=profile.brand_state,
        brand_gstin=profile.brand_gstin,
        booking_date=None,
    )
    included_bills = []
    extra_excluded_notes: list[str] = []
    for stored_bill, fresh_result in zip(
        eligible_bills, initial_batch.bills, strict=True
    ):
        if (
            fresh_result.safe_end_state == SafeEndState.AUTO_VERIFIED
            and fresh_result.posted_to_ledger
        ):
            included_bills.append(stored_bill)
            continue
        first_exc = fresh_result.exceptions[0] if fresh_result.exceptions else None
        reason = (
            f"{first_exc.code} — {first_exc.narration.strip()}"
            if first_exc is not None
            else "bill could not be verified"
        )
        extra_excluded_notes.append(
            f"Bill {stored_bill.bill_id} ({fresh_result.vendor_name or stored_bill.draft.vendor_name or 'Supplier'}) "
            f"was left out of this CA audit pack: {reason}"
        )
    purchase_batch = reconcile_purchase_bill_batch(
        [b.draft for b in included_bills],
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
            "Verified purchase ledger has a hard integrity block.",
        )
        return _audit_pack_blocked_response("PURCHASE_BILL_HARD_BLOCK", hard_note)

    all_excluded_notes = list(
        dict.fromkeys([*excluded_bill_notes, *extra_excluded_notes])
    )
    merged_compile_warnings = list(
        dict.fromkeys([*ctx["compile_warnings"], *all_excluded_notes])
    )
    compile_exceptions = list(ctx["compile_exceptions"])
    if extra_excluded_notes:
        compile_exceptions.extend(
            ReconciliationException(
                source="export_guard",
                code="BILL_EXCLUDED_FROM_FILING",
                severity=SafeEndState.NEEDS_REVIEW,
                bucket=TriageBucket.C,
                amount_diff=Decimal("0.00"),
                narration=note,
            )
            for note in extra_excluded_notes
        )
    resolved_audit_state = ctx["final_state"]
    if all_excluded_notes and resolved_audit_state == SafeEndState.AUTO_VERIFIED:
        resolved_audit_state = SafeEndState.NEEDS_REVIEW

    period_start_date = date(int(period[2:]), int(period[:2]), 1)
    fy = indian_fy_for_date(period_start_date)
    quarter = indian_quarter_for_date(period_start_date)
    tds_quarter_entries = store.tds.list_all_tds(company_id=cid, financial_year=fy, quarter=quarter)
    tds_period_entries = [e for e in tds_quarter_entries if e.return_period == period]

    original_bill_files: list[tuple[str, str, str, bytes]] = []
    for b in included_bills:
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
            period_bills=included_bills,
            gstr2b_recon=ctx["replayed_gstr2b_recon"],
            purchase_batch=purchase_batch,
            tds_quarter_entries=tds_quarter_entries,
            tds_period_entries=tds_period_entries,
            original_bill_files=original_bill_files,
            opening_credit_ledger=ctx["opening_credit_ledger"],
            compile_warnings=merged_compile_warnings,
            compile_exceptions=compile_exceptions,
            final_state=resolved_audit_state,
            require_auto_verified=req.require_auto_verified,
            practitioner_name=req.practitioner_name,
            period_credit_notes=ctx["period_credit_notes"],
            marketplace_sales=ctx["marketplace_sales"],
            bank_lines_to_sort=read_month_bank_status(
                store.list_bank_recon_runs(company_id=cid, return_period=period, limit=20)
            ).lines_to_sort,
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
                "excluded_bill_notes": all_excluded_notes,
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
            "X-Lemon-Excluded-Bills-Count": str(len(all_excluded_notes)),
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/api/v1/export/ca-audit-pack/{return_period}")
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


@router.post("/api/v1/export/ca-audit-pack/{return_period}")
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
