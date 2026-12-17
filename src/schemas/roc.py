"""Core Pydantic v2 schemas: ROC compliance, director KYC, CA handoff, and audit pack schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from datetime import date
from decimal import Decimal
from enum import Enum
from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import EntityType, MAX_SAFE_MONEY, SafeEndState, default_today_ist
from src.schemas.gst import ReconciliationException

__all__ = [
    "ROCFormStatus",
    "DINStatus",
    "PractitionerRole",
    "ROCComplianceRequest",
    "ROCFilingItem",
    "BoardMinutesChecklistItem",
    "ROCComplianceResult",
    "DirectorKYCRecord",
    "Dir3KycRequest",
    "DirectorKYCEvaluation",
    "Dir3KycResult",
    "CACSHandoffRequest",
    "DataRoomDocumentItem",
    "CACSHandoffResult",
    "CAAuditPackFileEntry",
    "CAAuditPackRequest",
    "CAAuditPackMetadata",
]


class ROCFormStatus(str, Enum):
    FILED = "filed"
    UPCOMING = "upcoming"
    DUE_SOON = "due_soon"
    OVERDUE = "overdue"
    NOT_APPLICABLE = "not_applicable"


class DINStatus(str, Enum):
    APPROVED = "approved"
    DEACTIVATED_NON_FILING = "deactivated_non_filing"


class PractitionerRole(str, Enum):
    STATUTORY_AUDITOR_CA = "statutory_auditor_ca"
    PRACTISING_CS = "practising_cs"
    TAX_CA_ADVISOR = "tax_ca_advisor"
    IP_TRADEMARK_ADVOCATE = "ip_trademark_advocate"


class ROCComplianceRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_name: str = Field(
        default="Lemon Apparel Studio Pvt. Ltd.", min_length=1, max_length=200
    )
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    cin_or_llpin: str = Field(default="U14101MH2025PTC412345", max_length=32)
    incorporation_date: date = Field(
        default=date(2025, 5, 1), ge=date(1950, 1, 1), le=date(2100, 12, 31)
    )
    fy_end_date: date = Field(
        default=date(2026, 3, 31), ge=date(2015, 3, 31), le=date(2100, 12, 31)
    )
    as_of_date: date = Field(
        default_factory=default_today_ist, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
    agm_date: date | None = Field(
        default=None, ge=date(2015, 1, 1), le=date(2100, 12, 31)
    )
    paid_up_capital_inr: Decimal = Field(
        default=Decimal("1000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    turnover_inr: Decimal = Field(
        default=Decimal("22000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    llp_contribution_inr: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    is_holding_or_subsidiary: bool = False
    inc20a_filed: bool = True
    adt1_filed: bool = True
    aoc4_filed: bool = False
    mgt7_filed: bool = False
    has_loans_advances_or_exempt_deposits: bool = True
    dpt3_filed: bool = True
    msme_overdue_45d_amount_inr: Decimal = Field(
        default=Decimal("185000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    msme1_filed: bool = False
    llp_form11_filed: bool = False
    llp_form8_filed: bool = False
    board_meetings_held_in_cy: int = Field(default=2, ge=-10, le=365)
    director_count: int = Field(default=2, ge=-5, le=50)
    persist_audit: bool = True


class ROCFilingItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    form_code: str
    title: str
    due_date: date | None = None
    days_remaining: int | None = None
    overdue_days: int = 0
    status: ROCFormStatus
    accrued_additional_fee_inr: Decimal = Field(default=Decimal("0.00"))
    penalty_note: str = ""
    law_reference: str = ""
    plain_english_action: str = ""


class BoardMinutesChecklistItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    item_code: str
    title: str
    required: bool = True
    status: str = "ready"  # ready | attention_needed | exempt
    law_reference: str = ""
    plain_english_note: str = ""


class ROCComplianceResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    service_positioning: str = "ROC Deadline Tracker & CA Audit Data Room"
    live_mca_filing_supported: bool = False
    honest_scope_note: str = (
        "Tracks MCA/ROC statutory deadlines and Sec 403 late-fee exposure only. "
        "Lemon does not perform live MCA V3 portal filing; share the Complete CA Audit Pack ZIP "
        "with your independent CA or CS for certification and filing."
    )
    safe_end_state: SafeEndState
    brand_name: str
    entity_type: EntityType
    roc_applicable: bool = True
    is_small_company: bool = False
    llp_statutory_audit_required: bool = False
    annual_return_form: str = ""
    inc20a_days_remaining: int | None = None
    total_accrued_late_fee_inr: Decimal = Field(default=Decimal("0.00"))
    overdue_forms_count: int = 0
    filings: tuple[ROCFilingItem, ...] = ()
    minutes_checklist: tuple[BoardMinutesChecklistItem, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class DirectorKYCRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    din: str = Field(..., min_length=1, max_length=16)
    director_name: str = Field(..., min_length=1, max_length=200)
    role: str = Field(default="Director", min_length=1, max_length=80)
    last_kyc_fy_end_year: int = Field(default=2025, ge=2000, le=2100)
    din_status: DINStatus = DINStatus.APPROVED
    contact_or_address_changed_date: date | None = Field(
        default=None, ge=date(2006, 1, 1), le=date(2100, 12, 31)
    )
    event_update_filed: bool = False


class Dir3KycRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_name: str = Field(
        default="Lemon Apparel Studio Pvt. Ltd.", min_length=1, max_length=200
    )
    as_of_date: date = Field(
        default_factory=default_today_ist, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
    directors: list[DirectorKYCRecord] = Field(default_factory=list, max_length=50)
    persist_audit: bool = True


class DirectorKYCEvaluation(BaseModel):
    model_config = ConfigDict(frozen=True)

    din: str
    director_name: str
    role: str
    next_triennial_due_date: date
    event_30day_due_date: date | None = None
    status: ROCFormStatus
    reactivation_fee_exposure_inr: Decimal = Field(default=Decimal("0.00"))
    plain_english_note: str = ""


class Dir3KycResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    brand_name: str
    as_of_date: date
    rule_reference: str = "MCA Notification G.S.R. 943(E) (effective March 31, 2026)"
    directors_checked: int = 0
    overdue_or_deactivated_count: int = 0
    total_reactivation_fee_exposure_inr: Decimal = Field(default=Decimal("0.00"))
    evaluations: tuple[DirectorKYCEvaluation, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class CACSHandoffRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_name: str = Field(
        default="Lemon Apparel Studio Pvt. Ltd.", min_length=1, max_length=200
    )
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    cin_or_llpin: str = Field(default="U14101MH2025PTC412345", max_length=32)
    fy_label: str = Field(default="FY 2025-26", min_length=1, max_length=40)
    practitioner_name: str = Field(..., min_length=1, max_length=200)
    practitioner_role: PractitionerRole = PractitionerRole.STATUTORY_AUDITOR_CA
    practitioner_membership_no: str = Field(default="", max_length=32)
    engagement_scope: str = Field(..., min_length=1, max_length=400)
    platform_commission_pct: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    referral_fee_inr: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    direct_engagement_and_billing: bool = True
    lemon_collects_professional_fee: bool = False
    includes_star_ratings_or_rankings: bool = False
    includes_public_bidding_or_discount_ads: bool = False
    same_firm_provides_bookkeeping_and_audit: bool = False
    include_workspace_books: bool = True
    persist_audit: bool = True


class DataRoomDocumentItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    doc_code: str
    title: str
    category: str
    ready: bool = True
    plain_english_note: str = ""


class CACSHandoffResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    service_positioning: str = "ROC Deadline Tracker & CA Audit Data Room"
    live_mca_filing_supported: bool = False
    honest_scope_note: str = (
        "Offline CA Audit Data Room & ROC Deadline Tracker only. Lemon does not file forms "
        "directly on MCA V3; share the SHA-256-verified CA Audit Pack ZIP with your independent CA/CS."
    )
    audit_pack_download_url: str = ""
    safe_end_state: SafeEndState
    brand_name: str
    entity_type: EntityType
    fy_label: str
    practitioner_name: str
    practitioner_role: PractitionerRole
    practitioner_membership_no: str
    ethics_compliant: bool = True
    auditor_independent_sec144: bool = True
    platform_commission_inr: Decimal = Field(default=Decimal("0.00"))
    workspace_books_attached: bool = False
    workspace_verified_bills_count: int = 0
    workspace_pending_bills_count: int = 0
    workspace_audit_events_count: int = 0
    bundle_sha256: str = ""
    documents: tuple[DataRoomDocumentItem, ...] = ()
    ethics_attestations: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class CAAuditPackFileEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    sha256: str
    size_bytes: int = Field(..., ge=0)
    category: str


class CAAuditPackRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    company_id: str | None = None
    as_of_date: date | None = None
    carry_forward_bill_ids: list[str] = Field(default_factory=list)
    opening_itc_igst: Decimal | None = Field(
        default=None, ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    opening_itc_cgst: Decimal | None = Field(
        default=None, ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    opening_itc_sgst: Decimal | None = Field(
        default=None, ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    require_auto_verified: bool = False
    persist_audit: bool = True
    practitioner_name: str = Field(default="", max_length=200)


class CAAuditPackMetadata(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    filing_ready: bool
    service_positioning: str = "ROC Deadline Tracker & CA Audit Data Room"
    live_mca_filing_supported: bool = False
    honest_scope_note: str = (
        "Offline CA Audit Data Room & ROC Deadline Tracker only. Lemon does not perform live MCA V3 or GSTN portal filing."
    )
    company_id: str
    company_name: str
    brand_gstin: str
    brand_state: str
    entity_type: EntityType
    return_period: str
    financial_year: str
    quarter: str
    generated_at_utc: str
    filename: str
    zip_sha256: str
    zip_size_bytes: int = Field(..., ge=0)
    files_count: int = Field(..., ge=0)
    original_bills_attached_count: int = Field(..., ge=0)
    books_balanced: bool
    trial_balance_dr_inr: Decimal = Field(default=Decimal("0.00"))
    trial_balance_cr_inr: Decimal = Field(default=Decimal("0.00"))
    vouchers_count: int = Field(default=0, ge=0)
    gstr1_valid: bool
    gstr3b_valid: bool
    files: tuple[CAAuditPackFileEntry, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""
