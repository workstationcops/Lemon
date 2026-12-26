"""One way to add files: create a batch, send the files, start it and ask how far it is."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, File, UploadFile
from fastapi.responses import JSONResponse

from src.api import intake

router = APIRouter()


def _not_possible(exc: intake.IntakeError, status: int = 422) -> JSONResponse:
    return JSONResponse(status_code=status, content={"status": "error", "error": str(exc)})


@router.post("/api/v1/intake/batches")
def create_batch_endpoint() -> dict[str, Any]:
    return intake.create_batch().as_json()


@router.post("/api/v1/intake/batches/{batch_id}/files")
async def add_files_endpoint(
    batch_id: str, files: Annotated[list[UploadFile], File()]
) -> JSONResponse:
    try:
        batch = intake.get_batch(batch_id)
        for one in files:
            intake.add_file(batch, one.filename or "file", await one.read())
    except intake.IntakeError as exc:
        return _not_possible(exc)
    return JSONResponse(status_code=200, content={"batch_id": batch.id, "total": len(batch.files)})


@router.post("/api/v1/intake/batches/{batch_id}/run")
def run_batch_endpoint(batch_id: str) -> JSONResponse:
    try:
        batch = intake.get_batch(batch_id)
    except intake.IntakeError as exc:
        return _not_possible(exc, 404)
    intake.start_batch(batch)
    return JSONResponse(status_code=202, content=batch.as_json())


@router.get("/api/v1/intake/batches/{batch_id}")
def batch_status_endpoint(batch_id: str) -> JSONResponse:
    try:
        return JSONResponse(status_code=200, content=intake.get_batch(batch_id).as_json())
    except intake.IntakeError as exc:
        return _not_possible(exc, 404)
