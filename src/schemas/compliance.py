"""Core Pydantic v2 schemas: compliance calendar, regulatory feed, and government scheme schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from datetime import date
from decimal import Decimal
from enum import Enum
from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import EntityType, MAX_SAFE_MONEY, SafeEndState, default_today_ist
from src.schemas.gst import ReconciliationException
from src.schemas.launch import BusinessActivityModel, MSMETier

__all__ = [
    "DeadlineCategory",
    "DeadlineUrgency",
    "AlertSeverity",
    "SchemeEligibilityStatus",
    "WorkspaceComplianceSignals",
    "ComplianceProfileRequest",
    "ComplianceDeadlineItem",
    "ComplianceCalendarResult",
    "RegulatoryAlertItem",
    "RegulatoryFeedResult",
    "GovtSchemeEvaluation",
    "GovtSchemesResult",
    "ComplianceOverviewResult",
]


class DeadlineCategory(str, Enum):
    GST = "gst"
    TDS = "tds"
    INCOME_TAX = "income_tax"
    EXPORT = "export"
    ROC_MCA = "roc_mca"


class DeadlineUrgency(str, Enum):
    DUE_TODAY = "due_today"
    URGENT = "urgent"
    UPCOMING_SOON = "upcoming_soon"
    SCHEDULED = "scheduled"


class AlertSeverity(str, Enum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class SchemeEligibilityStatus(str, Enum):
    ELIGIBLE = "eligible"
    PARTIALLY_ELIGIBLE_CONDITIONS = "partially_eligible_conditions"
    NOT_ELIGIBLE = "not_eligible"


class WorkspaceComplianceSignals(BaseModel):
    model_config = ConfigDict(frozen=True)

    hydrated_from_workspace: bool = False
    saved_bills_count: int = 0
    pending_approval_count: int = 0
    has_foreign_saas_bills: bool = False
    verified_rcm_igst_payable: Decimal = Field(default=Decimal("0.00"))
    pending_rcm_igst_payable: Decimal = Field(default=Decimal("0.00"))
    has_reverse_charge_bills: bool = False
    verified_reverse_charge_gst: Decimal = Field(default=Decimal("0.00"))
    pending_reverse_charge_gst: Decimal = Field(default=Decimal("0.00"))
    has_meta_india_bills: bool = False
    meta_india_bill_total: Decimal = Field(default=Decimal("0.00"))
    has_sec_17_5_bills: bool = False
    blocked_sec_17_5_itc: Decimal = Field(default=Decimal("0.00"))
    has_inventory_or_packaging_bills: bool = False
    at_risk_gstr2b_itc: Decimal = Field(default=Decimal("0.00"))
    cod_pending_total: Decimal = Field(default=Decimal("0.00"))


class ComplianceProfileRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_name: str = Field(default="Lemon Apparel Studio Pvt. Ltd.", min_length=1, max_length=200)
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    brand_state: str = "MH"
    brand_gstin: str = "27AABCL1234C1Z4"
    product_category: str = "apparel"
    activity_model: BusinessActivityModel = BusinessActivityModel.CONTRACT_JOB_WORK_OWN_DESIGN
    prior_fy_turnover_inr: Decimal = Field(
        default=Decimal("15000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    aato_inr: Decimal = Field(
        default=Decimal("22000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    plant_machinery_investment_inr: Decimal = Field(
        default=Decimal("800000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    business_age_years: int = Field(default=2, ge=0, le=100)
    gst_registered: bool = True
    qrmp_opted: bool = False
    ships_interstate: bool = True
    sells_on_marketplace: bool = False
    exports_goods: bool = True
    export_turnover_inr: Decimal = Field(
        default=Decimal("2400000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    has_export_lut_active: bool = False
    uses_foreign_saas_usd: bool = True
    runs_meta_india_ads: bool = True
    buys_from_micro_small_vendors: bool = True
    has_udyam: bool = False
    plans_trademark_filing: bool = True
    planned_tm_classes: int = Field(default=2, ge=1, le=45)
    as_of_date: date = Field(
        default_factory=default_today_ist, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
    horizon_days: int = Field(default=120, ge=1, le=365)
    use_workspace_books: bool = False
    workspace_signals: WorkspaceComplianceSignals | None = None


class ComplianceDeadlineItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    deadline_id: str
    category: DeadlineCategory
    form_code: str
    title: str
    due_date: date
    days_remaining: int
    urgency: DeadlineUrgency
    mandatory: bool = True
    law_reference: str
    penalty_or_interest_note: str
    auth_note: str = ""
    plain_english_action: str
    return_period: str = ""  # month of a monthly or quarterly GST return, MMYYYY


class ComplianceCalendarResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    brand_name: str
    entity_type: EntityType
    brand_state: str
    qrmp_opted: bool
    qrmp_state_group: str = ""
    as_of_date: date
    horizon_days: int
    total_deadlines: int = 0
    urgent_count: int = 0
    next_deadline: ComplianceDeadlineItem | None = None
    deadlines: tuple[ComplianceDeadlineItem, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class RegulatoryAlertItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    rule_id: str
    title: str
    severity: AlertSeverity
    category: DeadlineCategory
    law_reference: str
    effective_date: str
    triggered_by: str
    book_amount_inr: Decimal | None = None
    plain_english_summary: str
    action_required: str


class RegulatoryFeedResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    brand_name: str
    hydrated_from_workspace: bool = False
    total_alerts: int = 0
    critical_or_high_count: int = 0
    alerts: tuple[RegulatoryAlertItem, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class GovtSchemeEvaluation(BaseModel):
    model_config = ConfigDict(frozen=True)

    scheme_id: str
    name: str
    authority: str
    status: SchemeEligibilityStatus
    benefit_type: str
    verified_direct_savings_inr: Decimal = Field(default=Decimal("0.00"))
    cashflow_unlocked_inr: Decimal = Field(default=Decimal("0.00"))
    conditional_reimbursement_inr: Decimal = Field(default=Decimal("0.00"))
    official_portal_url: str
    conditions_or_blockers: tuple[str, ...] = ()
    honest_reality_check: str
    action_steps: tuple[str, ...] = ()


class GovtSchemesResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    brand_name: str
    entity_type: EntityType
    msme_tier: MSMETier
    activity_model: BusinessActivityModel
    total_direct_savings_inr: Decimal = Field(default=Decimal("0.00"))
    total_cashflow_unlocked_inr: Decimal = Field(default=Decimal("0.00"))
    total_conditional_reimbursement_inr: Decimal = Field(default=Decimal("0.00"))
    eligible_count: int = 0
    conditional_count: int = 0
    not_eligible_count: int = 0
    schemes: tuple[GovtSchemeEvaluation, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class ComplianceOverviewResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    brand_name: str
    entity_type: EntityType
    brand_state: str
    msme_tier: MSMETier
    workspace_signals: WorkspaceComplianceSignals
    calendar: ComplianceCalendarResult
    regulatory_feed: RegulatoryFeedResult
    govt_schemes: GovtSchemesResult
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""
