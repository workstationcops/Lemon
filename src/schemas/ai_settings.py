"""Request and response bodies for the AI settings screen. Money is strings."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AIStatusResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    key_saved: bool
    key_preview: str
    enabled: bool
    consent_given: bool
    consent_at: str
    consent_outdated: bool = False
    model_label: str
    monthly_budget_inr: str
    spent_this_month_inr: str
    remaining_inr: str
    month_label: str
    calls_this_month: int
    paused: bool
    pause_reason: str
    managed_by_environment: bool
    what_is_sent: list[str]
    datalab_key_saved: bool = False
    datalab_key_preview: str = ""
    datalab_enabled: bool = False


class AISettingsUpdateRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool | None = None
    consent: bool | None = None
    # Checked by hand so a bad value gets a plain sentence, not a schema error.
    monthly_budget_inr: Any = None


class DatalabKeyRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    value: str = Field(max_length=4096)


class AIKeyCheckResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    ok: bool
    reason: str  # "" when the key works, else a machine-readable reason
    message: str
    model_label: str
