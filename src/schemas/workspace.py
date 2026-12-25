"""Core Pydantic v2 schemas: multi-company workspace state, profile, chat, and audit schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool

from src.schemas.common import EntityType, MAX_SAFE_MONEY, SafeEndState
from src.schemas.gst import GSPOutwardSupplyLine, Posting, ReconciliationException
from src.schemas.bills import (
    ExpenseCategory,
    PurchaseBillDraft,
    PurchaseBillResult,
    ReverseChargeKind,
)
from src.schemas.gstr2b import (
    GSTR2BDateQuestion,
    GSTR2BNearMatchSuggestion,
    VendorWhatsAppNudge,
)

__all__ = [
    "CompanyRecord",
    "CompanyCreateRequest",
    "CompanyGSTINRecord",
    "CompanyGSTINCreateRequest",
    "AutonomyMode",
    "FxRule",
    "CompanyRulesRequest",
    "BrandProfile",
    "StoredPurchaseBill",
    "WorkspaceSalesSnapshot",
    "WorkspaceSalesMonth",
    "LateSupplierBill",
    "WorkspaceGSTR2BSnapshot",
    "ChatCitation",
    "ChatMessageRecord",
    "AuditEventRecord",
    "WorkspaceStateResponse",
    "BrandProfileUpdateRequest",
    "WorkspaceConfirmRequest",
    "BackupDownloadRequest",
    "WorkspaceBillSaveRequest",
    "WorkspaceBillApproveRequest",
    "SameAnswerRequest",
    "WorkspaceBulkApproveBillsRequest",
    "ChatAskRequest",
    "ChatAskResponse",
    "SecretUpdateRequest",
]


class CompanyRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    company_id: str
    brand_name: str
    gstin: str = ""
    state_code: str = "MH"
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    prior_fy_turnover_inr: Decimal = Field(
        default=Decimal("15000000.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    fy_start_month: int = Field(default=4, ge=1, le=12)
    is_active: bool = True
    is_sample: bool = False
    created_at: str = ""
    updated_at: str = ""


class CompanyCreateRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    company_id: str = ""
    brand_name: str = Field(..., min_length=1, max_length=200)
    gstin: str = ""
    state_code: str = "MH"
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    prior_fy_turnover_inr: Decimal = Field(
        default=Decimal("15000000.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    fy_start_month: int = Field(default=4, ge=1, le=12)


class CompanyGSTINRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    gstin_id: str
    company_id: str
    gstin: str
    state_code: str
    label: str = "Primary"
    is_primary: bool = False
    created_at: str = ""


class CompanyGSTINCreateRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    gstin: str = Field(..., min_length=15, max_length=15)
    state_code: str = ""
    label: str = "Additional State"
    is_primary: bool = False


class AutonomyMode(StrEnum):
    AUTOPILOT = "autopilot"  # book clear bills, ask only when an answer is needed
    STRICT = "strict"  # ask about every bill that is not plain


class FxRule(StrEnum):
    OFFICIAL = "official"  # the official rate of the bill's date
    BILL = "bill"  # the rate printed on the bill, when there is one


class BrandProfile(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_id: str = "default"
    brand_name: str = ""
    brand_gstin: str = ""
    brand_state: str = "MH"
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    prior_fy_turnover_inr: Decimal = Field(
        default=Decimal("15000000.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    updated_at: str = ""
    autonomy_mode: AutonomyMode = AutonomyMode.AUTOPILOT
    fx_rule: FxRule = FxRule.OFFICIAL


class CompanyRulesRequest(BaseModel):
    """How much Lemon does by itself. A field left out stays as it is."""

    model_config = ConfigDict(frozen=True)

    autonomy_mode: AutonomyMode | None = None
    fx_rule: FxRule | None = None
    company_id: str | None = None


class StoredPurchaseBill(BaseModel):
    model_config = ConfigDict(frozen=True)

    bill_id: str
    draft: PurchaseBillDraft
    result: PurchaseBillResult
    has_document: bool = False
    updated_at: str = ""
    company_id: str = "default"
    return_period: str = ""
    invoice_fy: str = ""


class WorkspaceSalesSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str
    recon_date: date
    seller_state: str
    safe_end_state: SafeEndState
    # Both are about the orders of the file, whenever they came back.
    net_gst_sales_total: Decimal = Field(default=Decimal("0.00"))
    rto_credit_notes_total: Decimal = Field(default=Decimal("0.00"))
    # The orders of the month less what came back in the month, as the GST return counts them.
    # Only worked out for the page of one month.
    sales_after_returns_total: Decimal | None = None
    cod_pending_total: Decimal = Field(default=Decimal("0.00"))
    weight_discrepancy_total: Decimal = Field(default=Decimal("0.00"))
    bank_received_total: Decimal = Field(default=Decimal("0.00"))
    exceptions_count: int = 0
    exceptions: tuple[ReconciliationException, ...] = ()
    created_at: str = ""
    company_id: str = "default"
    return_period: str = ""


class WorkspaceSalesMonth(BaseModel):
    """Newest saved sales and marketplace results of one month, for the To-Do page."""

    model_config = ConfigDict(frozen=True)

    return_period: str = ""
    exceptions: tuple[ReconciliationException, ...] = ()
    outward_lines: tuple[GSPOutwardSupplyLine, ...] = ()
    cod_pending_total: Decimal = Field(default=Decimal("0.00"))
    weight_discrepancy_total: Decimal = Field(default=Decimal("0.00"))
    marketplace_problems: tuple[ReconciliationException, ...] = ()
    marketplace_channels: tuple[str, ...] = ()


class LateSupplierBill(BaseModel):
    model_config = ConfigDict(frozen=True)

    bill_id: str = ""
    vendor_name: str = ""
    invoice_no: str = ""
    invoice_date: date | None = None
    gst: Decimal = Field(default=Decimal("0.00"))
    return_period: str = ""


class WorkspaceGSTR2BSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str
    return_period: str = ""
    recipient_gstin: str = ""
    safe_end_state: SafeEndState
    safe_claimable_itc_table_4a5: Decimal = Field(default=Decimal("0.00"))
    rcm_itc_table_4a3: Decimal = Field(default=Decimal("0.00"))
    rcm_itc_table_4a2: Decimal = Field(default=Decimal("0.00"))
    at_risk_itc_missing_or_mismatch: Decimal = Field(default=Decimal("0.00"))
    ineligible_itc_table_4d1: Decimal = Field(default=Decimal("0.00"))
    unbooked_only_in_2b_itc: Decimal = Field(default=Decimal("0.00"))
    whatsapp_nudges: tuple[VendorWhatsAppNudge, ...] = ()
    late_bills: tuple[LateSupplierBill, ...] = ()
    near_match_suggestions: tuple[GSTR2BNearMatchSuggestion, ...] = ()
    date_questions: tuple[GSTR2BDateQuestion, ...] = ()
    plain_english_summary: str = ""
    created_at: str = ""
    company_id: str = "default"


class ChatCitation(BaseModel):
    model_config = ConfigDict(frozen=True)

    label: str
    value: str
    source: str


class ChatMessageRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    msg_id: str
    role: str
    content: str
    mode: str = "deterministic_grounded"
    citations: tuple[ChatCitation, ...] = ()
    ai_cost_inr: Decimal = Field(default=Decimal("0.00"))
    created_at: str = ""


class AuditEventRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: str
    entity_type: str
    entity_id: str
    action: str
    actor: str = "founder"
    detail: str
    created_at: str = ""


class WorkspaceStateResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    db_engine: str = "sqlite_local"
    seeded: bool = False
    is_sample_company: bool = False
    sample_entries_count: int = 0
    notice: str = ""
    active_company_id: str = "default"
    active_return_period: str = ""
    available_return_periods: tuple[str, ...] = ()
    schema_version: int = 2
    brand_profile: BrandProfile
    total_bills: int = 0
    auto_verified_bills_count: int = 0
    pending_approval_count: int = 0
    hard_blocked_bills_count: int = 0
    verified_goods_itc: Decimal = Field(default=Decimal("0.00"))
    verified_services_itc: Decimal = Field(default=Decimal("0.00"))
    verified_rcm_igst_payable: Decimal = Field(default=Decimal("0.00"))
    pending_review_itc: Decimal = Field(default=Decimal("0.00"))
    blocked_sec_17_5_itc: Decimal = Field(default=Decimal("0.00"))
    books_balanced: bool = True
    trial_balance: tuple[Posting, ...] = ()
    pending_bills: tuple[StoredPurchaseBill, ...] = ()
    verified_bills: tuple[StoredPurchaseBill, ...] = ()
    latest_sales_recon: WorkspaceSalesSnapshot | None = None
    latest_gstr2b_recon: WorkspaceGSTR2BSnapshot | None = None
    chat_messages: tuple[ChatMessageRecord, ...] = ()
    audit_events: tuple[AuditEventRecord, ...] = ()


class BrandProfileUpdateRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_name: str = Field(..., min_length=1, max_length=200)
    brand_gstin: str = ""
    brand_state: str = "MH"
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    prior_fy_turnover_inr: Decimal = Field(
        default=Decimal("15000000.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )


class WorkspaceConfirmRequest(BaseModel):
    """Anything that removes or replaces books needs an explicit yes."""

    model_config = ConfigDict(frozen=True)

    confirm: StrictBool = False


class BackupDownloadRequest(BaseModel):
    """Optional password for a downloaded backup; it travels only in the request body."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    password: SecretStr = SecretStr("")


class WorkspaceBillSaveRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    draft: PurchaseBillDraft
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
    return_period: str | None = None
    company_id: str | None = None


class WorkspaceBillApproveRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    vendor_name: str | None = None
    vendor_gstin: str | None = None
    invoice_no: str | None = None
    invoice_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
    clear_invoice_date: bool = False
    place_of_supply: str | None = None
    hsn_or_sac: str | None = None
    description: str | None = None
    currency: str | None = None
    usd_amount: Decimal | None = Field(
        default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    taxable_value: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    cgst: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    sgst: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    igst: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    total_amount: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    round_off: Decimal | None = Field(
        default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    other_charges: Decimal | None = Field(
        default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    founder_category: ExpenseCategory | None = None
    rcm_choice: ReverseChargeKind | None = None
    claim_credit: bool | None = None
    buyer_gstin_on_bill: bool | None = None
    gst_record_date: date | None = None
    """The date in the GST records that the founder compared with the bill."""
    clear_choices: tuple[
        Literal["founder_category", "rcm_choice", "buyer_gstin_on_bill"], ...
    ] = ()
    """Answers to take back, so Lemon decides again."""
    compared: Literal["", "yes", "skipped"] = ""
    """The answer to "Is this bill right?". What is corrected with it says what was wrong."""
    fx_rate: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=Decimal("100000.00"))
    fx_rate_source: str | None = None
    fx_rate_date: date | None = None
    founder_approved: bool = True
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )


class SameAnswerRequest(BaseModel):
    """One answer for several bills that ask the same question."""

    model_config = ConfigDict(frozen=True)

    bill_ids: tuple[str, ...] = Field(..., min_length=1, max_length=500)
    question_key: str = Field(..., min_length=1)
    answer: str = Field(..., min_length=1)


class WorkspaceBulkApproveBillsRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    bill_ids: tuple[str, ...] = ()
    company_id: str | None = None


class ChatAskRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    question: str = Field(..., min_length=1, max_length=1200)


class ChatAskResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    user_message: ChatMessageRecord
    assistant_message: ChatMessageRecord
    pending_approval_count: int = 0
    suggested_questions: tuple[str, ...] = ()


class SecretUpdateRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    key: str = Field(..., min_length=1, max_length=80)
    value: str = Field(..., min_length=1, max_length=4096)
