"""Core Pydantic v2 schemas: Indian D2C TDS calculation, register, and export schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from datetime import date
from decimal import Decimal
from enum import Enum
from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import EntityType, MAX_SAFE_MONEY, SafeEndState, default_today_ist

__all__ = [
    "MetaTDSVendorKind",
    "TDSSection",
    "TDSDeducteeType",
    "TDSCheckRequest",
    "TDSCheckResult",
    "TDSRegisterCreateRequest",
    "TDSRegisterEntryRecord",
    "TDSVendorFYSummary",
    "Challan281Row",
    "TDSRegisterExportResult",
]


class MetaTDSVendorKind(str, Enum):
    META_INDIA = "meta_india"
    META_IRELAND = "meta_ireland"
    FOREIGN_SAAS = "foreign_saas"
    DOMESTIC_AGENCY = "domestic_agency"


class TDSSection(str, Enum):
    SEC_194C = "194C"
    SEC_194O = "194O"
    SEC_194H = "194H"
    SEC_194J_TECH = "194J_TECH"
    SEC_194J_PROF = "194J_PROF"
    SEC_194J_DIRECTOR = "194J_DIRECTOR"
    SEC_194I_PLANT = "194I_PLANT"
    SEC_194I_LAND = "194I_LAND"
    SEC_194Q = "194Q"
    SEC_195 = "195"


class TDSDeducteeType(str, Enum):
    INDIVIDUAL_HUF = "individual_huf"
    FIRM_LLP = "firm_llp"
    COMPANY = "company"
    FOREIGN_NON_RESIDENT = "foreign_non_resident"


class TDSCheckRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    entity_type: EntityType
    prior_fy_turnover_inr: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    vendor_kind: MetaTDSVendorKind = MetaTDSVendorKind.META_INDIA
    vendor_name: str = "Facebook India Online Services Pvt. Ltd."
    vendor_pan_available: bool = True
    invoice_taxable_inr: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    fy_cumulative_spend_inr: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    prior_tds_deducted_inr: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    invoice_date: date = Field(default_factory=default_today_ist, ge=date(2017, 7, 1), le=date(2100, 12, 31))
    usd_amount: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    fx_rate: Decimal = Field(default=Decimal("85.00"), le=Decimal("100000.00"))
    payee_is_individual: bool = False
    section: TDSSection | None = None
    deductee_type: TDSDeducteeType | None = None
    vendor_pan: str = ""
    vendor_gstin: str = ""
    invoice_no: str = ""
    month_cumulative_spend_inr: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    prior_month_tds_deducted_inr: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    prior_194i_plant_spend_inr: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    prior_194i_land_spend_inr: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    gst_rate: Decimal = Field(default=Decimal("0.18"), ge=Decimal("0.00"), le=Decimal("0.40"))
    sec_195_treaty_rate: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=Decimal("0.40"))
    dtaa_country: str = ""
    has_trc_and_form10f: bool = False
    apply_gst_rcm: bool = True


class TDSCheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    vendor_kind: MetaTDSVendorKind
    vendor_name: str
    tds_applicable: bool
    tds_section: str = ""
    tds_rate: Decimal = Field(default=Decimal("0.00"))
    tds_amount: Decimal = Field(default=Decimal("0.00"))
    prior_spend_catchup_tds: Decimal = Field(default=Decimal("0.00"))
    gst_forward_charge_18: Decimal = Field(default=Decimal("0.00"))
    rcm_applicable: bool = False
    rcm_igst_18: Decimal = Field(default=Decimal("0.00"))
    gross_invoice_inr: Decimal = Field(default=Decimal("0.00"))
    net_payable_to_vendor: Decimal = Field(default=Decimal("0.00"))
    tds_deposit_due_date: date | None = None
    form_26q_quarter: str = ""
    form_26q_due_date: date | None = None
    form_16a_meta_credit_note: str = ""
    plain_english_summary: str = ""
    warnings: tuple[str, ...] = ()
    section_code: str = ""
    section_enum: str = ""
    challan_281_section_code: str = ""
    challan_281_major_head: str = ""
    tds_return_form: str = ""
    financial_year: str = ""
    quarter: str = ""
    threshold_applied_inr: Decimal = Field(default=Decimal("0.00"))
    threshold_basis: str = ""
    effective_rule_note: str = ""
    taxable_base_for_tds: Decimal = Field(default=Decimal("0.00"))
    total_tds_payable: Decimal = Field(default=Decimal("0.00"))
    sec_206aa_applied: bool = False
    sec_195_dtaa_review_required: bool = False
    new_fy_cumulative_spend_inr: Decimal = Field(default=Decimal("0.00"))
    new_month_cumulative_spend_inr: Decimal = Field(default=Decimal("0.00"))


class TDSRegisterCreateRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    company_id: str | None = None
    section: TDSSection
    vendor_name: str = Field(..., min_length=1, max_length=200)
    vendor_pan: str = ""
    vendor_gstin: str = ""
    vendor_pan_available: bool = True
    deductee_type: TDSDeducteeType = TDSDeducteeType.COMPANY
    invoice_no: str = ""
    invoice_date: date = Field(..., ge=date(2017, 7, 1), le=date(2100, 12, 31))
    invoice_taxable_inr: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    gst_rate: Decimal = Field(default=Decimal("0.18"), ge=Decimal("0.00"), le=Decimal("0.40"))
    usd_amount: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    fx_rate: Decimal = Field(default=Decimal("85.00"), le=Decimal("100000.00"))
    entity_type: EntityType | None = None
    prior_fy_turnover_inr: Decimal | None = Field(default=None, le=MAX_SAFE_MONEY)
    vendor_kind: MetaTDSVendorKind | None = None
    sec_195_treaty_rate: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=Decimal("0.40"))
    dtaa_country: str = ""
    has_trc_and_form10f: bool = False
    apply_gst_rcm: bool = True


class TDSRegisterEntryRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    entry_id: str
    company_id: str
    financial_year: str
    return_period: str
    quarter: str
    invoice_date: date
    invoice_no: str = ""
    vendor_key: str
    vendor_name: str
    vendor_pan: str = ""
    vendor_gstin: str = ""
    deductee_type: TDSDeducteeType
    section_enum: TDSSection
    section_code: str
    threshold_bucket: str
    challan_281_code: str = ""
    challan_281_major_head: str = "0020"
    tds_return_form: str = "26Q"
    invoice_taxable_inr: Decimal
    gst_amount_inr: Decimal = Field(default=Decimal("0.00"))
    gross_invoice_inr: Decimal = Field(default=Decimal("0.00"))
    prior_fy_spend_inr: Decimal = Field(default=Decimal("0.00"))
    new_fy_cumulative_spend_inr: Decimal = Field(default=Decimal("0.00"))
    tds_applicable: bool = False
    tds_rate: Decimal = Field(default=Decimal("0.00"))
    tds_amount_inr: Decimal = Field(default=Decimal("0.00"))
    catchup_tds_inr: Decimal = Field(default=Decimal("0.00"))
    total_tds_payable_inr: Decimal = Field(default=Decimal("0.00"))
    net_payable_to_vendor_inr: Decimal = Field(default=Decimal("0.00"))
    rcm_igst_inr: Decimal = Field(default=Decimal("0.00"))
    sec_206aa_applied: bool = False
    sec_195_dtaa_review_required: bool = False
    tds_deposit_due_date: date | None = None
    form_26q_due_date: date | None = None
    safe_end_state: SafeEndState
    warnings: tuple[str, ...] = ()
    plain_english_summary: str = ""
    created_at: str = ""


class TDSVendorFYSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    company_id: str
    financial_year: str
    vendor_key: str
    threshold_bucket: str
    vendor_name: str
    vendor_pan: str = ""
    cumulative_taxable_inr: Decimal = Field(default=Decimal("0.00"))
    cumulative_tds_deducted_inr: Decimal = Field(default=Decimal("0.00"))
    entry_count: int = 0
    last_invoice_date: str = ""
    updated_at: str = ""


class Challan281Row(BaseModel):
    model_config = ConfigDict(frozen=True)

    financial_year: str
    assessment_year: str
    deduction_month: str
    return_period: str
    major_head_code: str
    major_head_label: str
    minor_head_code: str = "200"
    nature_of_payment_code: str
    section_code: str
    tds_return_form: str
    entry_count: int
    total_taxable_value_inr: Decimal
    regular_tds_inr: Decimal
    catchup_tds_inr: Decimal
    total_tds_payable_inr: Decimal
    deposit_due_date: date
    sec_206aa_entries_count: int = 0
    sec_195_review_count: int = 0


class TDSRegisterExportResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    company_id: str
    financial_year: str
    quarter: str = ""
    entry_count: int = 0
    form_26q_entry_count: int = 0
    sec_195_review_count: int = 0
    sec_206aa_count: int = 0
    total_taxable_inr: Decimal = Field(default=Decimal("0.00"))
    total_regular_tds_inr: Decimal = Field(default=Decimal("0.00"))
    total_catchup_tds_inr: Decimal = Field(default=Decimal("0.00"))
    total_tds_payable_inr: Decimal = Field(default=Decimal("0.00"))
    total_sec_195_remittance_inr: Decimal = Field(default=Decimal("0.00"))
    challan_281_rows: tuple[Challan281Row, ...] = ()
    challan_281_csv: str = ""
    form_26q_csv: str = ""
    form_27q_review_csv: str = ""
    vendor_fy_totals: tuple[TDSVendorFYSummary, ...] = ()
    warnings: tuple[str, ...] = ()
