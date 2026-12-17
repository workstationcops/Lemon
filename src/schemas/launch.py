"""Core Pydantic v2 schemas: business launch advisor, pre-flight, pricing, and trademark schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from decimal import Decimal
from enum import Enum
from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import EntityType, MAX_SAFE_MONEY, SafeEndState
from src.schemas.gst import ReconciliationException

__all__ = [
    "BusinessActivityModel",
    "MSMETier",
    "UdyamNICOption",
    "UdyamAdvisorRequest",
    "UdyamAdvisorResult",
    "PremisesType",
    "Reg01DocCheckItem",
    "Reg01PreFlightRequest",
    "Reg01PreFlightResult",
    "LaunchPricingSKUInput",
    "LaunchPricingSimRequest",
    "LaunchPricingSKUResult",
    "LaunchPricingSimResult",
    "TrademarkClassSuggestion",
    "TrademarkConflictHit",
    "TrademarkPreCheckRequest",
    "TrademarkPreCheckResult",
]


class BusinessActivityModel(str, Enum):
    IN_HOUSE_MANUFACTURING = "in_house_manufacturing"
    CONTRACT_JOB_WORK_OWN_DESIGN = "contract_job_work_own_design"
    PURE_RESELLING_TRADING = "pure_reselling_trading"
    SERVICES_ONLY = "services_only"


class MSMETier(str, Enum):
    MICRO = "micro"
    SMALL = "small"
    MEDIUM = "medium"
    LARGE_NOT_MSME = "large_not_msme"


class UdyamNICOption(BaseModel):
    model_config = ConfigDict(frozen=True)

    nic_5digit: str
    nic_2digit: str
    title: str
    activity_type: str
    category_key: str
    msme_samadhaan_eligible: bool
    sec_43bh_eligible: bool
    notes: str


class UdyamAdvisorRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    category_key: str = "apparel"
    activity_model: BusinessActivityModel = BusinessActivityModel.CONTRACT_JOB_WORK_OWN_DESIGN
    plant_machinery_investment_inr: Decimal = Field(
        default=Decimal("500000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    annual_turnover_inr: Decimal = Field(
        default=Decimal("3500000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    plans_trademark_filing: bool = True
    planned_tm_classes: int = Field(default=2, ge=1, le=45)


class UdyamAdvisorResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    msme_tier: MSMETier
    official_portal_url: str = "https://udyamregistration.gov.in"
    govt_fee_inr: Decimal = Field(default=Decimal("0.00"))
    recommended_primary_nic: UdyamNICOption | None = None
    recommended_secondary_nics: tuple[UdyamNICOption, ...] = ()
    trader_only_trap: bool = False
    msme_samadhaan_eligible: bool = False
    sec_43bh_eligible: bool = False
    tm_fee_without_udyam_inr: Decimal = Field(default=Decimal("0.00"))
    tm_fee_with_udyam_inr: Decimal = Field(default=Decimal("0.00"))
    tm_fee_savings_inr: Decimal = Field(default=Decimal("0.00"))
    udyam_before_tm_recommended: bool = False
    steps: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class PremisesType(str, Enum):
    OWNED = "owned"
    RENTED = "rented"
    CONSENT_FAMILY = "consent_family"
    COWORKING_VIRTUAL = "coworking_virtual"


class Reg01DocCheckItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    doc_code: str
    title: str
    required: bool
    status: str  # "ready", "missing", "fix_required"
    cbic_rule_ref: str
    plain_english_tip: str


class Reg01PreFlightRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    brand_state: str = "MH"
    premises_type: PremisesType = PremisesType.RENTED
    pan_number: str = ""
    expected_annual_turnover_inr: Decimal = Field(
        default=Decimal("1500000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    ships_interstate: bool = True
    sells_on_marketplace: bool = False
    uses_foreign_saas_usd: bool = True
    aadhaar_mobile_linked: bool = True
    has_pan_and_aadhaar: bool = True
    has_entity_constitution_doc: bool = True
    has_premises_agreement_or_noc: bool = True
    has_owner_utility_or_tax_bill: bool = True
    owner_name_matches_utility_bill: bool = True
    utility_bill_age_days: int = Field(default=25, ge=-3650, le=3650)
    has_head_lease_or_operator_noc: bool = False
    has_bank_proof_ready: bool = True
    has_director_class3_dsc: bool = True


class Reg01PreFlightResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    readiness_score_pct: int = 0
    gst_registration_mandatory: bool = False
    mandatory_reasons: tuple[str, ...] = ()
    expected_approval_timeline: str = ""
    physical_verification_risk: str = "low"
    filing_auth_mode: str = ""
    checklist: tuple[Reg01DocCheckItem, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    portal_compliance_note: str = ""
    plain_english_summary: str = ""


class LaunchPricingSKUInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    sku: str
    product_name: str
    mrp_inclusive: Decimal = Field(..., ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    discount_pct: Decimal = Field(
        default=Decimal("0.00"), ge=Decimal("-100.00"), le=Decimal("100.00")
    )
    discount_flat_inr: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    monthly_units: int = Field(default=100, ge=0, le=10000000)


class LaunchPricingSimRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    seller_state: str = "MH"
    buyer_state: str = "KA"
    skus: list[LaunchPricingSKUInput] = Field(..., min_length=1, max_length=50)


class LaunchPricingSKUResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    sku: str
    product_name: str
    safe_end_state: SafeEndState
    mrp_inclusive: Decimal = Field(default=Decimal("0.00"))
    discount_applied: Decimal = Field(default=Decimal("0.00"))
    paid_price: Decimal = Field(default=Decimal("0.00"))
    taxable_value: Decimal = Field(default=Decimal("0.00"))
    legal_gst_rate_pct: int = 0
    legal_gst_amount: Decimal = Field(default=Decimal("0.00"))
    in_mrp_dead_zone: bool = False
    coupon_cliff_triggered: bool = False
    over_tax_risk_per_unit: Decimal = Field(default=Decimal("0.00"))
    monthly_units: int = 0
    monthly_over_tax_leak: Decimal = Field(default=Decimal("0.00"))
    recommended_safe_mrp: Decimal | None = None
    plain_english_advice: str = ""


class LaunchPricingSimResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    total_skus: int = 0
    clean_skus_count: int = 0
    flagged_skus_count: int = 0
    blocked_skus_count: int = 0
    total_monthly_over_tax_leak: Decimal = Field(default=Decimal("0.00"))
    sku_results: tuple[LaunchPricingSKUResult, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class TrademarkClassSuggestion(BaseModel):
    model_config = ConfigDict(frozen=True)

    class_number: int
    title: str
    role: str
    reason: str


class TrademarkConflictHit(BaseModel):
    model_config = ConfigDict(frozen=True)

    existing_mark: str
    nice_class: int
    similarity_pct: int
    match_reason: str
    risk_level: str


class TrademarkPreCheckRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_name: str = Field(..., min_length=1, max_length=120)
    category_keys: list[str] = Field(default_factory=lambda: ["apparel"])
    include_class_35_retail: bool = True
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    has_udyam_or_dpiit: bool = False
    competitor_marks: list[str] = Field(default_factory=list, max_length=25)


class TrademarkPreCheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    normalized_brand_name: str
    phonetic_code: str
    suggested_classes: tuple[TrademarkClassSuggestion, ...] = ()
    total_classes: int = 0
    govt_fee_per_class_inr: Decimal = Field(default=Decimal("4500.00"))
    total_govt_fee_inr: Decimal = Field(default=Decimal("0.00"))
    potential_udyam_savings_inr: Decimal = Field(default=Decimal("0.00"))
    section_9_generic_risk: bool = False
    conflicts: tuple[TrademarkConflictHit, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    official_search_url: str = "https://tmrsearch.ipindia.gov.in/tmrpublicsearch/"
    legal_disclaimer: str = ""
    plain_english_summary: str = ""
