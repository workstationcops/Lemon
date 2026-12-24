"""Core Pydantic v2 schemas: Indian D2C TDS calculation, register, and export schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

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
    "TDSVendorOverviewRow",
    "TDSPendBillCandidate",
    "TDSCaCheck",
    "TDSOverviewResponse",
    "TDSPrePayCheckRequest",
    "TDSPrePayWarningResponse",
    "TDS_ACT_2025_EFFECTIVE_DATE",
    "tds_form_name",
    "tds_non_resident_form_text",
    "tds_statutory_regime_fields",
]

TDS_ACT_2025_EFFECTIVE_DATE = date(2026, 4, 1)

_TDS_FORM_2026_NAMES: dict[str, str] = {
    "26Q": "Form 140 (earlier Form 26Q)",
    "27Q": "Form 144 (earlier Form 27Q)",
    "16A": "Form 131 (earlier Form 16A)",
    "15CA": "Form 145 (earlier Form 15CA)",
    "15CB": "Form 146 (earlier Form 15CB)",
    "10F": "Form 41 (earlier Form 10F)",
}


def tds_form_name(old_form: str, on_date: date | None) -> str:
    """Return the TDS form name for a date: new 2025 Act name or legacy Form name."""
    raw = " ".join(str(old_form or "").strip().upper().split())
    key = raw
    if key.startswith("FORM"):
        key = key[4:].strip(" _-")
    key = key.replace(" ", "").replace("-", "").replace("_", "")
    legacy_name = f"Form {key}" if key else ""
    if on_date is not None and on_date >= TDS_ACT_2025_EFFECTIVE_DATE:
        return _TDS_FORM_2026_NAMES.get(key, legacy_name)
    return legacy_name


def tds_non_resident_form_text(payment_date: date | None) -> str:
    """Return the section 195 TDS return form label for a payment date."""
    return tds_form_name("27Q", payment_date)


def _legacy_section_for(section_value: str, section_code: str = "") -> str:
    raw = (section_value or "").strip().upper()
    if raw.startswith("SEC_"):
        raw = raw[4:]
    if raw.startswith("194J"):
        return "194J"
    if raw.startswith("194I"):
        return "194I"
    for code in ("194C", "194O", "194H", "194Q", "195"):
        if raw.startswith(code):
            return code
    cleaned = (section_code or "").strip().upper()
    return cleaned or raw


def tds_statutory_regime_fields(
    payment_date: date | None,
    section_value: str,
    section_code: str = "",
    legacy_form: str = "",
) -> dict[str, str]:
    """Return additive Income-tax Act 1961/2025 statutory labels by payment date."""
    legacy_section = _legacy_section_for(section_value, section_code)
    raw_form = (legacy_form or "").strip().upper()
    if raw_form in {"27Q", "FORM 27Q"}:
        legacy_form_ref = "Form 27Q"
    elif raw_form in {"26Q", "FORM 26Q"}:
        legacy_form_ref = "Form 26Q"
    else:
        legacy_form_ref = "Form 27Q" if legacy_section == "195" else "Form 26Q"
    uses_form_144 = legacy_form_ref == "Form 27Q" or legacy_section == "195"
    if payment_date is not None and payment_date >= TDS_ACT_2025_EFFECTIVE_DATE:
        return {
            "statutory_act": "Income-tax Act, 2025",
            "applicable_section_label": (
                f"Section 393 (formerly {legacy_section})"
                if legacy_section
                else "Section 393"
            ),
            "applicable_form": "Form 144" if uses_form_144 else "Form 140",
            "legacy_section_ref": legacy_section,
            "legacy_form_ref": legacy_form_ref,
        }
    if payment_date is None:
        return {
            "statutory_act": "",
            "applicable_section_label": (
                f"Section {legacy_section}" if legacy_section else ""
            ),
            "applicable_form": legacy_form_ref,
            "legacy_section_ref": legacy_section,
            "legacy_form_ref": legacy_form_ref,
        }
    return {
        "statutory_act": "Income-tax Act, 1961",
        "applicable_section_label": (
            f"Section {legacy_section}" if legacy_section else ""
        ),
        "applicable_form": legacy_form_ref,
        "legacy_section_ref": legacy_section,
        "legacy_form_ref": legacy_form_ref,
    }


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
    payment_date: date | None = None
    statutory_act: str = ""
    applicable_section_label: str = ""
    applicable_form: str = ""
    legacy_section_ref: str = ""
    legacy_form_ref: str = ""

    @model_validator(mode="after")
    def _fill_statutory_regime(self) -> "TDSCheckResult":
        if self.statutory_act or self.payment_date is None:
            return self
        fields = tds_statutory_regime_fields(
            self.payment_date,
            self.section_enum,
            self.section_code,
            self.tds_return_form,
        )
        for key, value in fields.items():
            if not getattr(self, key):
                object.__setattr__(self, key, value)
        return self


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
    include_saved_bills: bool = False  # log this vendor's earlier saved bills first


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
    statutory_act: str = ""
    applicable_section_label: str = ""
    applicable_form: str = ""
    legacy_section_ref: str = ""
    legacy_form_ref: str = ""
    from_bill_id: str = ""  # worked out from this saved bill, not logged by hand

    @model_validator(mode="after")
    def _fill_statutory_regime(self) -> "TDSRegisterEntryRecord":
        if self.statutory_act:
            return self
        fields = tds_statutory_regime_fields(
            self.invoice_date,
            self.section_enum.value,
            self.section_code,
            self.tds_return_form,
        )
        for key, value in fields.items():
            if not getattr(self, key):
                object.__setattr__(self, key, value)
        return self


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
    statutory_act: str = ""
    applicable_section_label: str = ""
    applicable_form: str = ""
    legacy_section_ref: str = ""


class TDSRegisterExportResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    company_id: str
    financial_year: str
    quarter: str = ""
    entry_count: int = 0
    form_26q_entry_count: int = 0
    form_140_entry_count: int = 0
    form_144_entry_count: int = 0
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
    form_140_csv: str = ""
    form_144_csv: str = ""
    vendor_fy_totals: tuple[TDSVendorFYSummary, ...] = ()
    warnings: tuple[str, ...] = ()


class TDSVendorOverviewRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    vendor_key: str
    vendor_name: str
    vendor_pan: str = ""
    pan_missing: bool = False
    threshold_bucket: str
    section_label: str
    financial_year: str
    cumulative_taxable_inr: Decimal = Field(default=Decimal("0.00"))
    cumulative_tds_deducted_inr: Decimal = Field(default=Decimal("0.00"))
    entry_count: int = 0
    last_invoice_date: str = ""
    threshold_limit_inr: Decimal = Field(default=Decimal("0.00"))
    threshold_period: str = "fy"  # "fy" | "monthly" | "single_or_fy" | "first_rupee" | "exempt"
    threshold_basis_label: str = ""
    headroom_inr: Decimal = Field(default=Decimal("0.00"))
    utilization_pct: Decimal = Field(default=Decimal("0.00"))
    warning_level: str = "safe"  # "safe" | "approaching" | "crossed" | "exempt"
    warning_message: str = ""
    unlogged_bill_count: int = 0  # saved bills counted here but not in the TDS register yet
    unlogged_taxable_inr: Decimal = Field(default=Decimal("0.00"))


class TDSPendBillCandidate(BaseModel):
    model_config = ConfigDict(frozen=True)

    bill_id: str
    vendor_name: str
    vendor_pan: str = ""
    vendor_gstin: str = ""
    invoice_no: str = ""
    invoice_date: date | None = None
    taxable_value: Decimal = Field(default=Decimal("0.00"))
    suggested_section: TDSSection
    deductee_type: TDSDeducteeType = TDSDeducteeType.COMPANY
    reason: str = ""


class TDSCaCheck(BaseModel):
    """Saved bills whose TDS Lemon does not work out by itself, in one line."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["foreign", "gateway", "unsure"]
    title: str
    detail: str
    vendor_names: tuple[str, ...] = ()
    bill_count: int = 0
    billed_inr: Decimal = Field(default=Decimal("0.00"))


class TDSOverviewResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    company_id: str
    financial_year: str
    quarter: str = ""
    available_fys: tuple[str, ...] = ()
    entity_type: EntityType
    prior_fy_turnover_inr: Decimal = Field(default=Decimal("0.00"))
    sole_prop_exempt: bool = False
    vendor_rows: tuple[TDSVendorOverviewRow, ...] = ()
    entries: tuple[TDSRegisterEntryRecord, ...] = ()
    bill_entries: tuple[TDSRegisterEntryRecord, ...] = ()  # from saved bills, nothing to log
    ca_checks: tuple[TDSCaCheck, ...] = ()
    challan_281_rows: tuple[Challan281Row, ...] = ()
    candidate_bills: tuple[TDSPendBillCandidate, ...] = ()
    total_taxable_inr: Decimal = Field(default=Decimal("0.00"))
    total_tds_payable_inr: Decimal = Field(default=Decimal("0.00"))
    vendors_approaching_count: int = 0
    vendors_crossed_count: int = 0
    sec_206aa_count: int = 0
    sec_195_review_count: int = 0


class TDSPrePayCheckRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    company_id: str | None = None
    section: TDSSection
    vendor_name: str = Field(..., min_length=1, max_length=200)
    vendor_pan: str = ""
    vendor_gstin: str = ""
    vendor_pan_available: bool = True
    deductee_type: TDSDeducteeType = TDSDeducteeType.COMPANY
    invoice_no: str = ""  # so the bill itself is not counted as an earlier one
    invoice_date: date = Field(default_factory=default_today_ist, ge=date(2017, 7, 1), le=date(2100, 12, 31))
    invoice_taxable_inr: Decimal = Field(..., gt=Decimal("0.00"), le=MAX_SAFE_MONEY)
    gst_rate: Decimal = Field(default=Decimal("0.18"), ge=Decimal("0.00"), le=Decimal("0.40"))
    vendor_kind: MetaTDSVendorKind | None = None
    sec_195_treaty_rate: Decimal | None = Field(
        default=None, ge=Decimal("0.00"), le=Decimal("0.40")
    )


class TDSPrePayWarningResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    vendor_name: str
    section: TDSSection
    financial_year: str
    prior_fy_spend_inr: Decimal = Field(default=Decimal("0.00"))
    prior_month_spend_inr: Decimal = Field(default=Decimal("0.00"))
    prior_tds_deducted_inr: Decimal = Field(default=Decimal("0.00"))
    new_fy_spend_inr: Decimal = Field(default=Decimal("0.00"))
    threshold_limit_inr: Decimal = Field(default=Decimal("0.00"))
    threshold_basis_label: str = ""
    headroom_before_inr: Decimal = Field(default=Decimal("0.00"))
    headroom_after_inr: Decimal = Field(default=Decimal("0.00"))
    crosses_threshold_now: bool = False
    already_above_threshold: bool = False
    approaching_threshold: bool = False
    warning_level: str = "safe"  # "safe" | "approaching" | "crossed" | "exempt"
    warning_headline: str = ""
    warning_detail: str = ""
    saved_bill_count: int = 0  # earlier saved bills counted, not in the TDS register yet
    saved_bills_inr: Decimal = Field(default=Decimal("0.00"))
    missed_tds_inr: Decimal = Field(default=Decimal("0.00"))  # TDS that was due on those bills
    calculation: TDSCheckResult
