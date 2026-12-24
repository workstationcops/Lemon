"""Domain FastAPI router: switching AI on or off, its consent, budget and keys."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from src import secrets as secret_store
from src.ai import datalab_reader, guard
from src.schema import (
    AIKeyCheckResponse,
    AISettingsUpdateRequest,
    AIStatusResponse,
    SafeEndState,
)
from src.schemas.ai_settings import DatalabKeyRequest

router = APIRouter()

_NO_STORE = {"Cache-Control": "no-store"}


def get_ai_transport() -> Any:
    """The network used by the key check; tests replace it."""
    return None


def _status_response() -> JSONResponse:
    body = AIStatusResponse.model_validate(guard.ai_status())
    return JSONResponse(content=body.model_dump(mode="json"), headers=_NO_STORE)


@router.get("/api/v1/ai/status", response_model=AIStatusResponse)
def ai_status_endpoint() -> JSONResponse:
    return _status_response()


@router.post("/api/v1/ai/settings", response_model=AIStatusResponse)
def ai_settings_endpoint(payload: AISettingsUpdateRequest) -> JSONResponse:
    try:
        secret_store.update_ai_settings(
            enabled=payload.enabled,
            consent=payload.consent,
            monthly_budget_inr=payload.monthly_budget_inr,
        )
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
    return _status_response()


@router.post("/api/v1/ai/check-key", response_model=AIKeyCheckResponse)
def ai_check_key_endpoint(
    transport: Annotated[Any, Depends(get_ai_transport)],
) -> JSONResponse:
    body = AIKeyCheckResponse.model_validate(guard.check_key(transport))
    return JSONResponse(content=body.model_dump(mode="json"), headers=_NO_STORE)


@router.post("/api/v1/ai/datalab-key", response_model=AIKeyCheckResponse)
def ai_save_datalab_key_endpoint(
    payload: DatalabKeyRequest, transport: Annotated[Any, Depends(get_ai_transport)]
) -> JSONResponse:
    """Try the key with Datalab, for free, and save it only when Datalab accepts it."""
    key = payload.value.strip()

    def outcome(ok: bool, reason: str, message: str) -> JSONResponse:
        body = AIKeyCheckResponse(ok=ok, reason=reason, message=message, model_label="Datalab")
        return JSONResponse(content=body.model_dump(mode="json"), headers=_NO_STORE)

    refused = "Datalab did not accept this key, so Lemon did not save it. Copy the whole key again."
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        return outcome(False, guard.WRONG_KEY, refused)
    try:
        datalab_reader.check_key(key, transport)
        secret_store.set_secret("DATALAB_API_KEY", key)
    except guard.AIError as exc:
        if exc.reason == guard.WRONG_KEY:
            return outcome(False, exc.reason, refused)
        return outcome(
            False,
            exc.reason,
            "Lemon could not check this key with Datalab, so it did not save it. Check your "
            "internet and try again in a few minutes.",
        )
    except ValueError as exc:
        return outcome(False, guard.FAILED, str(exc))
    return outcome(
        True, "", "Datalab accepted your key. It is on now and stays on every time Lemon starts."
    )
