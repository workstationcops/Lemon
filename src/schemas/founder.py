"""Core Pydantic v2 schemas: founder inbox, monthly snapshot, and assist response schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from decimal import Decimal
from enum import Enum
from typing import Any
from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import SafeEndState
from src.schemas.workspace import BrandProfile, ChatCitation

__all__ = [
    "FounderInboxCategory",
    "FounderInboxUrgency",
    "FounderInboxItem",
    "FounderMonthlySnapshot",
    "FounderInboxResponse",
    "FounderAssistRequest",
    "FounderAssistResponse",
]


class FounderInboxCategory(str, Enum):
    APPROVAL = "approval"
    MONEY_RECOVERY = "money_recovery"
    DEADLINE = "deadline"
    SETUP = "setup"


class FounderInboxUrgency(str, Enum):
    HIGH = "high"
    NORMAL = "normal"


class FounderInboxItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    category: FounderInboxCategory
    urgency: FounderInboxUrgency
    title: str
    plain_reason: str
    rupee_impact: Decimal | None = None
    rupee_impact_label: str = ""
    action_kind: str
    action_label: str
    action_payload: dict[str, Any] = Field(default_factory=dict)
    ca_technical_details: str = ""


class FounderMonthlySnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    money_in_inr: Decimal = Field(default=Decimal("0.00"))
    bills_credit_safe_inr: Decimal = Field(default=Decimal("0.00"))
    money_at_risk_inr: Decimal = Field(default=Decimal("0.00"))
    pending_count: int = 0
    total_bills: int = 0
    books_balanced: bool = True
    seeded: bool = False


class FounderInboxResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState = SafeEndState.AUTO_VERIFIED
    needs_onboarding: bool = False
    headline: str
    subline: str
    snapshot: FounderMonthlySnapshot
    items: tuple[FounderInboxItem, ...] = ()
    brand_profile: BrandProfile


class FounderAssistRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    question: str = Field(..., min_length=1, max_length=2000)


class FounderAssistResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    reply: str
    mode: str
    citations: tuple[ChatCitation, ...] = ()
    card_type: str = ""
    card_data: dict[str, Any] = Field(default_factory=dict)
    ca_details: str = ""
    suggested_followups: tuple[str, ...] = ()
    pending_approval_count: int = 0
