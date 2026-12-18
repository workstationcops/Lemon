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
)

from src.api.routers.bills import _bill_upload_error

router = APIRouter()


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
    recon = reconcile_gstr2b(
        doc,
        payload.bills,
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
    recon = reconcile_gstr2b(
        doc,
        drafts,
        brand_state=brand_state,
        brand_gstin=brand_gstin,
        booking_date=default_today_ist(),
    )
    recon = attach_gstr2b_near_match_suggestions(recon)
    return _safe_response(recon)
