"""Core Pydantic v2 schemas: browser co-pilot playbook, session, and helper schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from decimal import Decimal
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import EntityType, SafeEndState, default_return_period
from src.schemas.gst import ReconciliationException
from src.schemas.launch import BusinessActivityModel, PremisesType

__all__ = [
    "BrowserPortalType",
    "BrowserStepKind",
    "BrowserStepStatus",
    "BrowserPrefillField",
    "BrowserPlaybookStep",
    "BrowserPlaybookSummary",
    "BrowserRuntimeCapabilities",
    "BrowserSessionStartRequest",
    "BrowserStepAdvanceRequest",
    "BrowserHelperAskRequest",
    "BrowserHelperAskResponse",
    "BrowserPageSnapshot",
    "BrowserNavigateRequest",
    "BrowserActionRequest",
    "BrowserActionResponse",
    "BrowserSessionState",
    "BrowserTaskStartRequest",
    "BrowserTaskReplyRequest",
    "BrowserTaskQuestion",
    "BrowserTaskStep",
    "BrowserTaskView",
]


class BrowserPortalType(str, Enum):
    UDYAM_MSME = "udyam_msme"
    GST_REG01 = "gst_reg01"
    TRADEMARK_SEARCH = "trademark_search"
    GST_GSTR2B_DOWNLOAD = "gst_gstr2b_download"
    CUSTOM_WEBSITE = "custom_website"


class BrowserStepKind(str, Enum):
    PREFLIGHT_CHECK = "preflight_check"
    AUTO_PREFILL = "auto_prefill"
    HUMAN_GATE = "human_gate"


class BrowserStepStatus(str, Enum):
    PENDING = "pending"
    ACTIVE = "active"
    WAITING_HUMAN_GATE = "waiting_human_gate"
    COMPLETED = "completed"
    BLOCKED = "blocked"


class BrowserPrefillField(BaseModel):
    model_config = ConfigDict(frozen=True)

    field_key: str
    label: str
    value: str
    selector_hints: tuple[str, ...] = ()
    filled_in_browser: bool = False


class BrowserPlaybookStep(BaseModel):
    model_config = ConfigDict(frozen=True)

    step_index: int
    step_id: str
    title: str
    kind: BrowserStepKind
    status: BrowserStepStatus = BrowserStepStatus.PENDING
    portal_url: str
    human_gate_reason: str = ""
    plain_english_instruction: str
    dead_end_tip: str = ""
    fields_to_fill: tuple[BrowserPrefillField, ...] = ()
    audit_note: str = ""


class BrowserPlaybookSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    portal_type: BrowserPortalType
    title: str
    portal_host: str
    portal_url: str
    estimated_agency_savings_inr: Decimal = Field(default=Decimal("0.00"))
    govt_fee_note: str
    hard_human_gates: tuple[str, ...] = ()
    plain_english_summary: str


class BrowserRuntimeCapabilities(BaseModel):
    model_config = ConfigDict(frozen=True)

    playwright_installed: bool
    available_browsers: tuple[str, ...] = ()
    live_browser_ready: bool
    safety_policy: str


class BrowserSessionStartRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    portal_type: BrowserPortalType
    live_browser: bool = False
    brand_name: str = Field(min_length=1, max_length=200)
    legal_name_pan: str = Field(default="", max_length=200)
    pan: str = Field(default="", max_length=16)
    brand_gstin: str = Field(default="", max_length=20)
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    state_code: str = Field(default="", max_length=64)
    district: str = Field(default="", max_length=80)
    category: str = Field(default="", max_length=40)
    activity_model: BusinessActivityModel | None = None
    premises_type: PremisesType | None = None
    owner_name_matches_electricity_bill: bool | None = None
    has_noc_from_owner: bool | None = None
    email: str = Field(default="", max_length=120)
    mobile: str = Field(default="", max_length=20)
    return_period: str = Field(default_factory=default_return_period, max_length=12)
    udyam_registered: bool = False
    custom_url: str = Field(default="", max_length=500)
    custom_goal: str = Field(default="", max_length=400)


class BrowserStepAdvanceRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    human_gate_confirmed: bool = False
    auto_bypass_human_gate: bool = False
    founder_note: str = Field(default="", max_length=300)


class BrowserHelperAskRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    question: str = Field(..., min_length=2, max_length=400)


class BrowserHelperAskResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_id: str
    step_title: str
    answer: str
    mode: str
    ai_cost_inr: Decimal = Field(default=Decimal("0.00"))


class BrowserPageSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: str = ""
    title: str = ""
    text_excerpt: str = ""
    detected_human_gate: bool = False
    detected_human_gate_reason: str = ""
    visible_safe_links: tuple[str, ...] = ()
    captured_at: str = ""


class BrowserNavigateRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    url: str = Field(..., min_length=3, max_length=500)


class BrowserActionRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    action_type: str = Field(..., min_length=3, max_length=32)  # "navigate" | "click_text" | "fill_label"
    target: str = Field(..., min_length=1, max_length=500)
    value: str = Field(default="", max_length=400)


class BrowserActionResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    session_id: str
    action_type: str
    executed: bool
    page_snapshot: BrowserPageSnapshot | None = None
    plain_english_message: str


class BrowserSessionState(BaseModel):
    model_config = ConfigDict(frozen=True)

    session_id: str
    safe_end_state: SafeEndState
    portal_type: BrowserPortalType
    portal_title: str
    portal_url: str
    mode: str  # "guided_preview" | "live_browser"
    live_browser_active: bool = False
    session_status: str  # "preflight_blocked" | "ready_to_prefill" | "waiting_human_gate" | "completed" | "closed"
    current_step_index: int = 0
    total_steps: int = 0
    waiting_for_human_gate: bool = False
    active_human_gate_reason: str = ""
    estimated_agency_savings_inr: Decimal = Field(default=Decimal("0.00"))
    preflight_warnings: tuple[str, ...] = ()
    steps: tuple[BrowserPlaybookStep, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    custom_goal: str = ""
    last_page_snapshot: BrowserPageSnapshot | None = None
    plain_english_summary: str = ""
    created_at: str = ""
    updated_at: str = ""


class BrowserTaskStartRequest(BaseModel):
    """What the founder asks Lemon to do on a website, from Ask Lemon."""

    model_config = ConfigDict(frozen=True)

    goal: str = Field(min_length=1, max_length=2000)


class BrowserTaskReplyRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    question_id: str = Field(min_length=1, max_length=40)
    choice: Literal["allow", "always", "deny", "answer"]
    text: str = Field(default="", max_length=1000)


class BrowserTaskQuestion(BaseModel):
    """What Lemon waits for before it goes on."""

    model_config = ConfigDict(frozen=True)

    question_id: str
    # site: may Lemon use this website. action: may it press this. turn: the founder does this
    # part in the window. question: Lemon needs an answer. more: go on after many steps.
    kind: Literal["site", "action", "turn", "question", "more"]
    title: str
    detail: str = ""


class BrowserTaskStep(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    status: Literal["running", "done", "warning"]
    title: str
    detail: str = ""


class BrowserTaskView(BaseModel):
    """One website task, as Ask Lemon shows it."""

    model_config = ConfigDict(frozen=True)

    task_id: str
    goal: str
    status: Literal["working", "waiting", "done", "stopped", "failed"]
    # What Lemon found on a website is never checked by its own rules, so it stays needs_review.
    safe_end_state: SafeEndState = SafeEndState.NEEDS_REVIEW
    steps: tuple[BrowserTaskStep, ...] = ()
    question: BrowserTaskQuestion | None = None
    answer: str = ""
    website: str = ""
    page_title: str = ""
    picture_number: int = 0  # 0 = no picture yet
    ai_cost_inr: Decimal = Decimal("0.00")
