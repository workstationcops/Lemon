"""Domain FastAPI router: switching AI on or off, its consent, budget and key check."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse

from src import secrets as secret_store
from src.ai import guard
from src.schema import (
    AIKeyCheckResponse,
    AISettingsUpdateRequest,
    AIStatusResponse,
    SafeEndState,
)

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
