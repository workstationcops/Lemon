"""Domain FastAPI router: gstr2b endpoints."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, UploadFile
from fastapi.responses import JSONResponse


from src.ai.gstr2b_decisions import attach_gstr2b_near_match_suggestions
from src.engine.gstr2b import reconcile_gstr2b
from src.ingest.gstr2b_json import (
    MAX_GSTR2B_BYTES,
    load_sample_gstr2b_json,
    parse_gstr2b_json,
)
from src.schema import (
    default_return_period,
    default_today_ist,
    GSTR2BReconRequest,
    PurchaseBillDraft,
)



from src.api.deps import (
    _safe_response,
    _build_approved_sample_drafts,
    get_workspace_store,
)

from src.api.routers.bills import _bill_upload_error

router = APIRouter()


def _with_prior_period_workspace_bills(
    bills: list[PurchaseBillDraft],
    return_period: str,
) -> list[PurchaseBillDraft]:
    """Auto-include prior-period saved bills from the active workspace for late GSTR-2B matching."""
    period = return_period.strip()
    if len(period) != 6 or not period.isdigit():
        return list(bills)
    existing_ids = {b.bill_id for b in bills if b.bill_id.strip()}
    try:
        saved = get_workspace_store().get_saved_drafts()
    except Exception:
        return list(bills)
    merged = list(bills)
    for draft in saved:
        if draft.bill_id.strip() in existing_ids or draft.invoice_date is None:
            continue
        bill_period = f"{draft.invoice_date.month:02d}{draft.invoice_date.year:04d}"
        if bill_period != period:
            merged.append(draft)
            existing_ids.add(draft.bill_id.strip())
    return merged


@router.get("/api/v1/gstr2b/sample")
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
    recon = attach_gstr2b_near_match_suggestions(recon)
    return {
        "brand_state": brand_state,
        "brand_gstin": brand_gstin,
        "return_period": doc.return_period or default_return_period(),
        "gstr2b_json": gstr2b_json,
        "drafts": [d.model_dump(mode="json") for d in drafts],
        "recon": recon.model_dump(mode="json"),
    }


@router.post("/api/v1/gstr2b/reconcile")
def reconcile_gstr2b_endpoint(payload: GSTR2BReconRequest) -> JSONResponse:
    """Reconcile purchase bills against uploaded GSTN GSTR-2B JSON string."""
    if len(payload.gstr2b_json.encode("utf-8", errors="replace")) > MAX_GSTR2B_BYTES:
        return _bill_upload_error("GSTR-2B JSON exceeds 10 MB maximum upload limit.")
    doc = parse_gstr2b_json(payload.gstr2b_json)
    active_bills = _with_prior_period_workspace_bills(
        list(payload.bills), doc.return_period
    )
    recon = reconcile_gstr2b(
        doc,
        active_bills,
        brand_state=payload.brand_state,
        brand_gstin=payload.brand_gstin,
        booking_date=payload.booking_date,
    )
    recon = attach_gstr2b_near_match_suggestions(recon)
    return _safe_response(recon)


@router.post("/api/v1/gstr2b/upload")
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
    active_drafts = _with_prior_period_workspace_bills(drafts, doc.return_period)
    recon = reconcile_gstr2b(
        doc,
        active_drafts,
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=default_today_ist(),
    )
    recon = attach_gstr2b_near_match_suggestions(recon)
    return _safe_response(recon)
