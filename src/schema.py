"""Core Pydantic v2 schemas for Lemon D2C OS.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

IST_TIMEZONE = timezone(timedelta(hours=5, minutes=30))


def default_today_ist() -> date:
    """Return today's calendar date in India Standard Time (UTC+05:30)."""
    return datetime.now(IST_TIMEZONE).date()


def default_return_period(ref_date: date | None = None) -> str:
    """Return active MMYYYY GST return period for today (IST) or ref_date."""
    target = ref_date or default_today_ist()
    return f"{target.month:02d}{target.year:04d}"


class SafeEndState(str, Enum):
    """Every workflow and evaluation case must terminate in one of three safe end-states."""

    AUTO_VERIFIED = "auto_verified"
    HARD_INTEGRITY_BLOCK = "hard_integrity_block"
    NEEDS_REVIEW = "needs_review"


class TriageBucket(str, Enum):
    """Priority order for resolving failures: A -> B -> C."""

    A = "A"  # Deterministic / runtime / routing / crash bug
    B = "B"  # Extraction / rule / integration miss
    C = "C"  # Genuine source discrepancy requiring CA or founder review


class TaxSupplyType(str, Enum):
    INTRA_STATE = "intra_state"
    INTER_STATE = "inter_state"


class EntityType(str, Enum):
    PROPRIETORSHIP = "proprietorship"
    PARTNERSHIP = "partnership"
    LLP = "llp"
    PRIVATE_LIMITED = "private_limited"
    OPC = "opc"


class PaymentMode(str, Enum):
    PREPAID = "prepaid"
    COD = "cod"
    PARTIAL_COD = "partial_cod"


class ShipmentStatus(str, Enum):
    DISPATCHED = "dispatched"
    IN_TRANSIT = "in_transit"
    DELIVERED = "delivered"
    RTO_IN_TRANSIT = "rto_in_transit"
    RTO_DELIVERED = "rto_delivered"
    CANCELLED = "cancelled"
    LOST = "lost"


class LineItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    sku: str
    description: str
    hsn_code: str = ""
    quantity: Decimal = Field(default=Decimal("1"))
    mrp_inclusive: Decimal
    discount_amount: Decimal = Field(default=Decimal("0.00"))


class GSTCheckRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    mrp: Decimal
    discount: Decimal = Field(default=Decimal("0.00"))
    seller_state: str
    buyer_state: str
    category: str = "apparel"
    supply_date: date | None = Field(default=None, ge=date(1900, 1, 1), le=date(2100, 12, 31))


class GSTCheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    supply_type: TaxSupplyType
    paid_amount: Decimal
    taxable_value: Decimal
    gst_rate: Decimal
    cgst: Decimal = Decimal("0.00")
    sgst: Decimal = Decimal("0.00")
    igst: Decimal = Decimal("0.00")
    total_tax: Decimal = Decimal("0.00")
    over_tax_risk: Decimal = Decimal("0.00")
    triage_bucket: TriageBucket | None = None
    warnings: tuple[str, ...] = ()
    metadata: dict[str, Any] = Field(default_factory=dict)


class ReconciliationException(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: str
    code: str
    severity: SafeEndState
    bucket: TriageBucket
    amount_diff: Decimal
    narration: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class Posting(BaseModel):
    model_config = ConfigDict(frozen=True)

    account: str
    dr: Decimal = Field(default=Decimal("0.00"))
    cr: Decimal = Field(default=Decimal("0.00"))


class Voucher(BaseModel):
    model_config = ConfigDict(frozen=True)

    posting_date: date
    purpose: str
    lines: tuple[Posting, ...]


class ShopifyOrderLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    sku: str = ""
    title: str
    quantity: Decimal = Field(default=Decimal("1"))
    unit_price: Decimal = Field(default=Decimal("0.00"))
    line_discount: Decimal = Field(default=Decimal("0.00"))
    hsn_code: str = ""


class ShopifyOrder(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    order_date: date
    order_date_valid: bool = True
    raw_order_date: str = ""
    date_parse_error: str = ""
    financial_status: str = ""
    fulfillment_status: str = ""
    cancelled_at: date | None = None
    payment_mode: PaymentMode = PaymentMode.PREPAID
    payment_gateway: str = ""
    buyer_name: str = ""
    buyer_state: str = ""
    buyer_gstin: str = ""
    subtotal: Decimal = Field(default=Decimal("0.00"))
    shipping: Decimal = Field(default=Decimal("0.00"))
    discount_amount: Decimal = Field(default=Decimal("0.00"))
    taxes: Decimal = Field(default=Decimal("0.00"))
    total: Decimal = Field(default=Decimal("0.00"))
    refunded_amount: Decimal = Field(default=Decimal("0.00"))
    currency: str = "INR"
    lines: tuple[ShopifyOrderLine, ...] = ()
    notes: str = ""


class ShiprocketShipment(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    awb: str
    courier_name: str = ""
    status: ShipmentStatus
    payment_mode: PaymentMode = PaymentMode.COD
    order_amount: Decimal = Field(default=Decimal("0.00"))
    cod_amount: Decimal = Field(default=Decimal("0.00"))
    cod_remitted_amount: Decimal = Field(default=Decimal("0.00"))
    remittance_utr: str = ""
    remittance_date: date | None = None
    forward_freight: Decimal = Field(default=Decimal("0.00"))
    rto_freight: Decimal = Field(default=Decimal("0.00"))
    weight_discrepancy_charge: Decimal = Field(default=Decimal("0.00"))
    dispatch_date: date | None = None
    rto_delivered_date: date | None = None
    date_parse_errors: tuple[str, ...] = ()


class RazorpaySettlement(BaseModel):
    model_config = ConfigDict(frozen=True)

    entity_id: str
    order_id: str
    transaction_type: str = "payment"
    gross_amount: Decimal = Field(default=Decimal("0.00"))
    gateway_fee: Decimal = Field(default=Decimal("0.00"))
    gateway_tax: Decimal = Field(default=Decimal("0.00"))
    net_credit: Decimal = Field(default=Decimal("0.00"))
    settlement_utr: str = ""
    settlement_date: date | None = None
    date_parse_errors: tuple[str, ...] = ()


class CreditNote(BaseModel):
    model_config = ConfigDict(frozen=True)

    credit_note_no: str
    credit_note_date: date
    original_order_id: str
    awb: str = ""
    buyer_state: str = ""
    buyer_gstin: str = ""
    reason: str
    supply_type: TaxSupplyType
    taxable_value: Decimal
    cgst: Decimal = Field(default=Decimal("0.00"))
    sgst: Decimal = Field(default=Decimal("0.00"))
    igst: Decimal = Field(default=Decimal("0.00"))
    total_value: Decimal
    hsn_code: str = ""
    uqc: str = "PCS"
    quantity: Decimal = Field(default=Decimal("1"))


class SalesReconRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    seller_state: str
    shopify_csv: str
    shiprocket_csv: str = ""
    razorpay_csv: str = ""
    recon_date: date | None = None
    company_id: str | None = None
    return_period: str | None = None


class RCMCheckRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    usd_amount: Decimal
    fx_rate: Decimal = Field(default=Decimal("85.00"))


# --- F03 Schemas: Multi-Slab GST 2.0, Table 12A/12B, Inverted Duty, TDS 194C, Rule 46 Invoices ---


class HSNRateSchedule(BaseModel):
    model_config = ConfigDict(frozen=True)

    effective_from: date
    effective_to: date | None = None
    rate_rule: str = "flat"  # "flat", "value_threshold_2500", "value_threshold_1000", "value_threshold"
    flat_rate: Decimal = Field(default=Decimal("0.18"))
    low_rate: Decimal = Field(default=Decimal("0.05"))
    high_rate: Decimal = Field(default=Decimal("0.18"))
    threshold_pretax: Decimal = Field(default=Decimal("0.00"))
    notification_ref: str = ""


class HSNEntry(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: str
    chapter: str
    category: str
    description: str
    rate_rule: str  # "flat" or "value_threshold_2500"/"value_threshold_1000"/"value_threshold"
    flat_rate: Decimal = Field(default=Decimal("0.18"))
    low_rate: Decimal = Field(default=Decimal("0.05"))
    high_rate: Decimal = Field(default=Decimal("0.18"))
    threshold_pretax: Decimal = Field(default=Decimal("0.00"))
    uqc: str = "PCS"
    is_service: bool = False
    effective_from: date = Field(default=date(2025, 9, 22))
    effective_to: date | None = None
    notification_ref: str = "Notification No. 09/2025-CT(R)"
    rate_schedules: tuple[HSNRateSchedule, ...] = ()


class GSTINValidationResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    gstin: str
    valid: bool
    state_code: str = ""
    state_name: str = ""
    pan: str = ""
    error: str = ""


MAX_SAFE_MONEY = Decimal("1000000000000.00")
MAX_SAFE_QTY = Decimal("1000000000")
MIN_SAFE_QTY = Decimal("0.0001")


class MultiSlabItemInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    sku: str = ""
    description: str
    hsn_code: str = ""
    quantity: Decimal = Field(default=Decimal("1"), le=MAX_SAFE_QTY)
    mrp_inclusive: Decimal = Field(le=MAX_SAFE_MONEY)
    discount_amount: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    uqc: str = ""


class MultiSlabItemResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    sku: str
    description: str
    hsn_code: str
    category: str
    uqc: str
    quantity: Decimal
    unit_paid: Decimal
    paid_amount: Decimal
    taxable_value: Decimal
    gst_rate: Decimal
    cgst: Decimal = Field(default=Decimal("0.00"))
    sgst: Decimal = Field(default=Decimal("0.00"))
    igst: Decimal = Field(default=Decimal("0.00"))
    total_tax: Decimal = Field(default=Decimal("0.00"))
    over_tax_risk: Decimal = Field(default=Decimal("0.00"))
    warnings: tuple[str, ...] = ()


class Table12HSNRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    table: str  # "12A_B2B" or "12B_B2C"
    hsn_code: str
    description: str
    uqc: str
    total_quantity: Decimal
    total_value: Decimal
    taxable_value: Decimal
    gst_rate: Decimal
    cgst: Decimal = Field(default=Decimal("0.00"))
    sgst: Decimal = Field(default=Decimal("0.00"))
    igst: Decimal = Field(default=Decimal("0.00"))


class MultiSlabCheckRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    seller_state: str
    buyer_state: str
    buyer_gstin: str = ""
    aato_inr: Decimal = Field(default=Decimal("20000000"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    is_combo_pack: bool = False
    combo_price_inclusive: Decimal | None = Field(default=None, le=MAX_SAFE_MONEY)
    items: list[MultiSlabItemInput]
    supply_date: date | None = Field(default=None, ge=date(1900, 1, 1), le=date(2100, 12, 31))


class MultiSlabCheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    supply_type: TaxSupplyType
    is_b2b: bool
    buyer_gstin_valid: bool
    is_mixed_supply_combo: bool = False
    applied_combo_rate: Decimal | None = None
    total_paid: Decimal = Field(default=Decimal("0.00"))
    total_taxable: Decimal = Field(default=Decimal("0.00"))
    total_cgst: Decimal = Field(default=Decimal("0.00"))
    total_sgst: Decimal = Field(default=Decimal("0.00"))
    total_igst: Decimal = Field(default=Decimal("0.00"))
    total_tax: Decimal = Field(default=Decimal("0.00"))
    total_over_tax_risk: Decimal = Field(default=Decimal("0.00"))
    items: tuple[MultiSlabItemResult, ...] = ()
    table_12a_b2b: tuple[Table12HSNRow, ...] = ()
    table_12b_b2c: tuple[Table12HSNRow, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    supply_date: date | None = None


class SKUHsnOverrideRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    override_id: str
    company_id: str = "default"
    sku: str
    hsn_code: str
    description: str = ""
    uqc: str = ""
    custom_gst_rate: Decimal | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    notes: str = ""
    updated_by: str = "founder"
    created_at: str = ""
    updated_at: str = ""


class SKUHsnOverrideUpsertRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    sku: str
    hsn_code: str
    description: str = ""
    uqc: str = ""
    custom_gst_rate: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=Decimal("1.00"))
    effective_from: date | None = Field(default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31))
    effective_to: date | None = Field(default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31))
    notes: str = ""
    company_id: str | None = None


class InvertedDutyCheckRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    output_gst_payable: Decimal = Field(le=MAX_SAFE_MONEY)
    input_goods_itc: Decimal = Field(le=MAX_SAFE_MONEY)
    input_services_itc: Decimal = Field(le=MAX_SAFE_MONEY)
    inverted_turnover: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    total_adjusted_turnover: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)


class InvertedDutyCheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    output_gst_payable: Decimal
    input_goods_itc: Decimal
    input_services_itc: Decimal
    total_input_itc: Decimal
    max_refundable_goods_itc: Decimal
    trapped_services_itc: Decimal
    net_itc_carried_forward: Decimal
    plain_english_summary: str
    warnings: tuple[str, ...] = ()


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


class Rule46InvoiceRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    invoice_no: str
    invoice_date: date = Field(ge=date(2017, 7, 1), le=date(2100, 12, 31))
    supplier_name: str
    supplier_gstin: str
    supplier_address: str
    supplier_state: str
    buyer_name: str
    buyer_gstin: str = ""
    buyer_address: str = ""
    buyer_state: str
    aato_inr: Decimal = Field(default=Decimal("20000000"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    reverse_charge: bool = False
    items: list[MultiSlabItemInput]


class Rule46InvoiceResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    invoice_no: str
    invoice_date: date
    is_b2b: bool
    place_of_supply: str
    supply_type: TaxSupplyType
    total_taxable: Decimal = Field(default=Decimal("0.00"))
    total_cgst: Decimal = Field(default=Decimal("0.00"))
    total_sgst: Decimal = Field(default=Decimal("0.00"))
    total_igst: Decimal = Field(default=Decimal("0.00"))
    grand_total: Decimal = Field(default=Decimal("0.00"))
    amount_in_words: str = ""
    items: tuple[MultiSlabItemResult, ...] = ()
    table_12_rows: tuple[Table12HSNRow, ...] = ()
    validation_errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    html_preview: str = ""


class GSPOutwardSupplyLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    doc_no: str = Field(..., min_length=1, max_length=64)
    supply_kind: str = "b2c"  # "b2b" | "b2c" | "cdnr_credit_note" | expanded GSTN kinds
    recipient_gstin: str = ""
    place_of_supply: str = "27"
    hsn_code: str = ""
    taxable_value: Decimal = Field(..., ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    cgst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    sgst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    igst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    doc_date: date | None = None
    uqc: str = ""
    quantity: Decimal = Field(default=Decimal("1"), ge=Decimal("0"), le=MAX_SAFE_QTY)
    gst_rate_pct: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("100"))
    cess: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    reverse_charge: bool = False
    inv_typ: str = "R"  # "R", "SEWP", "SEWOP", "DE", "CBW"
    orig_doc_no: str = ""
    cdnur_typ: str = ""  # "B2CL", "EXPWP", "EXPWOP"


class SalesReconSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    total_orders: int
    prepaid_orders: int
    cod_orders: int
    delivered_or_dispatched_orders: int
    rto_orders: int
    cancelled_or_unshipped_orders: int
    gross_sales_total: Decimal = Field(default=Decimal("0.00"))
    rto_credit_notes_total: Decimal = Field(default=Decimal("0.00"))
    net_gst_sales_total: Decimal = Field(default=Decimal("0.00"))
    prepaid_expected_total: Decimal = Field(default=Decimal("0.00"))
    prepaid_settled_net_total: Decimal = Field(default=Decimal("0.00"))
    gateway_fees_total: Decimal = Field(default=Decimal("0.00"))
    gateway_gst_itc_total: Decimal = Field(default=Decimal("0.00"))
    cod_expected_total: Decimal = Field(default=Decimal("0.00"))
    cod_remitted_total: Decimal = Field(default=Decimal("0.00"))
    cod_pending_total: Decimal = Field(default=Decimal("0.00"))
    freight_and_rto_charges_total: Decimal = Field(default=Decimal("0.00"))
    weight_discrepancy_total: Decimal = Field(default=Decimal("0.00"))
    rounding_drift_total: Decimal = Field(default=Decimal("0.00"))
    credit_notes: tuple[CreditNote, ...] = ()
    outward_lines: tuple[GSPOutwardSupplyLine, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    vouchers_posted: int = 0
    trial_balance: tuple[Posting, ...] = ()


# --- F04 Schemas: Scattered Purchase Bill Vault & Multimodal Extractor ---


class PurchaseBillSource(str, Enum):
    PDF_DIGITAL = "pdf_digital"
    WHATSAPP_PHOTO = "whatsapp_photo"
    TEXT_PASTE = "text_paste"
    SAMPLE_PACK = "sample_pack"
    GMAIL_SYNC = "gmail_sync"


class ExpenseCategory(str, Enum):
    INVENTORY_GOODS = "inventory_goods"
    PACKAGING_GOODS = "packaging_goods"
    META_ADS_SERVICE = "meta_ads_service"
    LOGISTICS_SERVICE = "logistics_service"
    PAYMENT_GATEWAY_SERVICE = "payment_gateway_service"
    FOREIGN_SAAS_RCM = "foreign_saas_rcm"
    BLOCKED_SEC_17_5 = "blocked_sec_17_5"
    OTHER_OVERHEAD = "other_overhead"


class PurchaseBillDraft(BaseModel):
    model_config = ConfigDict(frozen=True)

    bill_id: str = ""
    source: PurchaseBillSource = PurchaseBillSource.TEXT_PASTE
    filename: str = ""
    vendor_name: str = ""
    vendor_gstin: str = ""
    invoice_no: str = ""
    invoice_date: date | None = None
    place_of_supply: str = ""
    hsn_or_sac: str = ""
    description: str = ""
    currency: str = "INR"
    usd_amount: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    fx_rate: Decimal = Field(default=Decimal("85.00"), ge=Decimal("0.00"), le=Decimal("100000.00"))
    fx_rate_source: str = ""
    fx_rate_date: date | None = None
    taxable_value: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    cgst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    sgst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    igst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    total_amount: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    category_hint: ExpenseCategory | None = None
    is_rcm_hint: bool = False
    sec_17_5_hint: bool = False
    confidence: Decimal = Field(
        default=Decimal("1.00"), ge=Decimal("0.00"), le=Decimal("1.00")
    )
    extractor_mode: str = "deterministic_text"
    ai_cost_inr: Decimal = Field(
        default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    raw_excerpt: str = ""
    founder_approved: bool = False


class PurchaseBillExtractRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    raw_text: str = ""
    filename: str = ""
    mime_type: str = ""
    file_base64: str = ""
    source: PurchaseBillSource = PurchaseBillSource.TEXT_PASTE
    brand_state: str = "MH"
    brand_gstin: str = ""
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )


class PurchaseBillVerifyRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    draft: PurchaseBillDraft
    brand_state: str = "MH"
    brand_gstin: str = ""
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )


class PurchaseBillBatchRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    bills: list[PurchaseBillDraft]
    brand_state: str = "MH"
    brand_gstin: str = ""
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )


class PurchaseBillResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    bill_id: str
    safe_end_state: SafeEndState
    posted_to_ledger: bool
    founder_approved: bool
    source: PurchaseBillSource
    filename: str
    extractor_mode: str
    confidence: Decimal
    ai_cost_inr: Decimal = Field(default=Decimal("0.00"))
    vendor_name: str
    vendor_gstin: str
    vendor_gstin_valid: bool
    vendor_state: str = ""
    invoice_no: str
    invoice_date: date | None = None
    hsn_or_sac: str = ""
    description: str = ""
    category: ExpenseCategory
    currency: str = "INR"
    usd_amount: Decimal = Field(default=Decimal("0.00"))
    fx_rate: Decimal = Field(default=Decimal("85.00"))
    fx_rate_source: str = ""
    fx_rate_date: date | None = None
    taxable_value: Decimal = Field(default=Decimal("0.00"))
    cgst: Decimal = Field(default=Decimal("0.00"))
    sgst: Decimal = Field(default=Decimal("0.00"))
    igst: Decimal = Field(default=Decimal("0.00"))
    total_amount: Decimal = Field(default=Decimal("0.00"))
    rounding_diff: Decimal = Field(default=Decimal("0.00"))
    is_rcm: bool = False
    rcm_igst_payable: Decimal = Field(default=Decimal("0.00"))
    sec_17_5_blocked: bool = False
    eligible_goods_itc: Decimal = Field(default=Decimal("0.00"))
    eligible_services_itc: Decimal = Field(default=Decimal("0.00"))
    blocked_itc: Decimal = Field(default=Decimal("0.00"))
    tds_194c_advisory: str = ""
    plain_english_summary: str = ""
    exceptions: tuple[ReconciliationException, ...] = ()
    warnings: tuple[str, ...] = ()
    vouchers_posted: int = 0
    trial_balance: tuple[Posting, ...] = ()


class PurchaseBillBatchResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    total_bills: int
    auto_verified_count: int
    needs_review_count: int
    hard_blocked_count: int
    posted_bills_count: int
    total_posted_expense: Decimal = Field(default=Decimal("0.00"))
    verified_goods_itc: Decimal = Field(default=Decimal("0.00"))
    verified_services_itc: Decimal = Field(default=Decimal("0.00"))
    verified_rcm_igst_payable: Decimal = Field(default=Decimal("0.00"))
    pending_review_itc: Decimal = Field(default=Decimal("0.00"))
    blocked_sec_17_5_itc: Decimal = Field(default=Decimal("0.00"))
    total_ai_cost_inr: Decimal = Field(default=Decimal("0.00"))
    bills: tuple[PurchaseBillResult, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    vouchers_posted: int = 0
    vouchers: tuple[Voucher, ...] = ()
    trial_balance: tuple[Posting, ...] = ()


# --- F05 Schemas: GSTR-2B ITC Leak Detector & CA Tally/Zoho Export Pack ---


class GSTR2BSection(str, Enum):
    B2B = "b2b"
    B2BA = "b2ba"
    CDNR = "cdnr"
    CDNRA = "cdnra"
    IMPG = "impg"
    IMPGSEZ = "impgsez"
    ISD = "isd"
    ISDA = "isda"
    ECOM = "ecom"
    ECOMA = "ecoma"


class GSTR2BMatchStatus(str, Enum):
    MATCHED = "matched"
    VALUE_MISMATCH = "value_mismatch"
    MISSING_IN_2B = "missing_in_2b"
    INELIGIBLE_SEC_17_5 = "ineligible_sec_17_5"
    ONLY_IN_2B = "only_in_2b"
    RCM_SELF_ASSESSED = "rcm_self_assessed"
    IMPORT_OF_GOODS = "import_of_goods"
    ISD_CREDIT = "isd_credit"


class GSTR2BInvoice(BaseModel):
    model_config = ConfigDict(frozen=True)

    supplier_gstin: str = ""
    supplier_name: str = ""
    doc_type: str = "INV"  # "INV", "CN", "DN", "BOE", "ISDI", "ISDC"
    invoice_no: str
    invoice_date: date | None = None
    place_of_supply: str = ""
    reverse_charge: bool = False
    itc_available: bool = True
    portal_reason: str = ""
    taxable_value: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    cgst: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    sgst: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    igst: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    cess: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    invoice_total: Decimal = Field(default=Decimal("0.00"), le=MAX_SAFE_MONEY)
    section: str = "b2b"
    is_amendment: bool = False
    original_doc_no: str = ""
    original_doc_date: date | None = None
    port_code: str = ""
    reference_date: date | None = None
    gstr3b_table: str = ""


class GSTR2BTaxHeads(BaseModel):
    model_config = ConfigDict(frozen=True)

    igst: Decimal = Field(default=Decimal("0.00"))
    cgst: Decimal = Field(default=Decimal("0.00"))
    sgst: Decimal = Field(default=Decimal("0.00"))
    cess: Decimal = Field(default=Decimal("0.00"))


class GSTR2BSummaryMismatch(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    reported: Decimal
    parsed: Decimal
    diff: Decimal


class GSTR2BSummaryAudit(BaseModel):
    model_config = ConfigDict(frozen=True)

    present: bool = False
    verified: bool = True
    parsed_available_totals: GSTR2BTaxHeads = Field(default_factory=GSTR2BTaxHeads)
    parsed_unavailable_totals: GSTR2BTaxHeads = Field(default_factory=GSTR2BTaxHeads)
    reported_available_totals: GSTR2BTaxHeads = Field(default_factory=GSTR2BTaxHeads)
    reported_unavailable_totals: GSTR2BTaxHeads = Field(default_factory=GSTR2BTaxHeads)
    mismatches: tuple[GSTR2BSummaryMismatch, ...] = ()


class GSTR2BDocument(BaseModel):
    model_config = ConfigDict(frozen=True)

    recipient_gstin: str = ""
    return_period: str = ""
    generated_date: str = ""
    invoices: tuple[GSTR2BInvoice, ...] = ()
    credit_debit_notes: tuple[GSTR2BInvoice, ...] = ()
    parse_errors: tuple[str, ...] = ()
    imports: tuple[GSTR2BInvoice, ...] = ()
    isd_credits: tuple[GSTR2BInvoice, ...] = ()
    itcsumm: GSTR2BSummaryAudit = Field(default_factory=GSTR2BSummaryAudit)
    section_counts: dict[str, int] = Field(default_factory=dict)
    unknown_sections: tuple[str, ...] = ()


class VendorWhatsAppNudge(BaseModel):
    model_config = ConfigDict(frozen=True)

    vendor_name: str
    vendor_gstin: str
    invoice_no: str
    invoice_date: date | None = None
    issue_status: GSTR2BMatchStatus
    stuck_itc: Decimal = Field(default=Decimal("0.00"))
    whatsapp_message: str
    wa_me_url: str


class GSTR2BMatchItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: GSTR2BMatchStatus
    supplier_gstin: str
    supplier_name: str
    invoice_no: str
    invoice_date: date | None = None
    books_taxable: Decimal = Field(default=Decimal("0.00"))
    books_tax: Decimal = Field(default=Decimal("0.00"))
    gstr2b_taxable: Decimal = Field(default=Decimal("0.00"))
    gstr2b_tax: Decimal = Field(default=Decimal("0.00"))
    tax_variance: Decimal = Field(default=Decimal("0.00"))
    safe_claimable_itc: Decimal = Field(default=Decimal("0.00"))
    at_risk_itc: Decimal = Field(default=Decimal("0.00"))
    ineligible_itc: Decimal = Field(default=Decimal("0.00"))
    action_required: str
    notes: tuple[str, ...] = ()
    section: str = "b2b"
    gstr3b_table: str = ""


class GSTR2BReconRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_state: str = "MH"
    brand_gstin: str = ""
    gstr2b_json: str
    bills: list[PurchaseBillDraft] = Field(default_factory=list)
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
    company_id: str | None = None


class GSTR2BReconResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    recipient_gstin: str = ""
    return_period: str = ""
    total_books_bills: int = 0
    total_2b_invoices: int = 0
    matched_count: int = 0
    value_mismatch_count: int = 0
    missing_in_2b_count: int = 0
    ineligible_count: int = 0
    only_in_2b_count: int = 0
    rcm_self_assessed_count: int = 0
    safe_claimable_itc_table_4a5: Decimal = Field(default=Decimal("0.00"))
    rcm_itc_table_4a3: Decimal = Field(default=Decimal("0.00"))
    at_risk_itc_missing_or_mismatch: Decimal = Field(default=Decimal("0.00"))
    ineligible_itc_table_4d1: Decimal = Field(default=Decimal("0.00"))
    unbooked_only_in_2b_itc: Decimal = Field(default=Decimal("0.00"))
    cdnr_net_itc_adjustment: Decimal = Field(default=Decimal("0.00"))
    net_itc_reversal_table_4b: Decimal = Field(default=Decimal("0.00"))
    items: tuple[GSTR2BMatchItem, ...] = ()
    whatsapp_nudges: tuple[VendorWhatsAppNudge, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""
    import_goods_itc_table_4a1: Decimal = Field(default=Decimal("0.00"))
    isd_itc_table_4a4: Decimal = Field(default=Decimal("0.00"))
    import_goods_count: int = 0
    isd_credit_count: int = 0
    itcsumm_present: bool = False
    itcsumm_verified: bool = True
    section_counts: dict[str, int] = Field(default_factory=dict)
    gstr3b_table_totals: dict[str, Decimal] = Field(default_factory=dict)
    gstr3b_table_heads: dict[str, GSTR2BTaxHeads] = Field(default_factory=dict)


class CAPackFormat(str, Enum):
    TALLY_XML = "tally_xml"
    ZOHO_CSV = "zoho_csv"
    GSTR2B_CSV = "gstr2b_csv"
    GSTR3B_JSON = "gstr3b_json"


class CAPackExportRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    export_format: CAPackFormat
    company_name: str = "Lemon Apparel Studio Pvt. Ltd."
    brand_state: str = "MH"
    brand_gstin: str = "27AABCL1234C1Z4"
    return_period: str = Field(default_factory=default_return_period)
    bills: list[PurchaseBillDraft] | None = None
    gstr2b_json: str = ""
    use_workspace_books: bool = False
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )


# --- F06 Schemas: Persistent Workspace, Approval Cards & Grounded Founder Chat ---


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


class BrandProfile(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_id: str = "default"
    brand_name: str = "Lemon Apparel Studio Pvt. Ltd."
    brand_gstin: str = "27AABCL1234C1Z4"
    brand_state: str = "MH"
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    prior_fy_turnover_inr: Decimal = Field(
        default=Decimal("15000000.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    updated_at: str = ""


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
    net_gst_sales_total: Decimal = Field(default=Decimal("0.00"))
    rto_credit_notes_total: Decimal = Field(default=Decimal("0.00"))
    cod_pending_total: Decimal = Field(default=Decimal("0.00"))
    weight_discrepancy_total: Decimal = Field(default=Decimal("0.00"))
    bank_received_total: Decimal = Field(default=Decimal("0.00"))
    exceptions_count: int = 0
    exceptions: tuple[ReconciliationException, ...] = ()
    created_at: str = ""
    company_id: str = "default"
    return_period: str = ""


class WorkspaceGSTR2BSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str
    return_period: str = ""
    recipient_gstin: str = ""
    safe_end_state: SafeEndState
    safe_claimable_itc_table_4a5: Decimal = Field(default=Decimal("0.00"))
    rcm_itc_table_4a3: Decimal = Field(default=Decimal("0.00"))
    at_risk_itc_missing_or_mismatch: Decimal = Field(default=Decimal("0.00"))
    ineligible_itc_table_4d1: Decimal = Field(default=Decimal("0.00"))
    unbooked_only_in_2b_itc: Decimal = Field(default=Decimal("0.00"))
    whatsapp_nudges: tuple[VendorWhatsAppNudge, ...] = ()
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
    taxable_value: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    cgst: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    sgst: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    igst: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    total_amount: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    fx_rate: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=Decimal("100000.00"))
    fx_rate_source: str | None = None
    fx_rate_date: date | None = None
    founder_approved: bool = True
    booking_date: date | None = Field(
        default=None, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )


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


# --- F07 Schemas: Free Launch Toolkit (Udyam NIC, REG-01 Pre-Flight, Launch Pricing & TM Pre-Check) ---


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


# --- F08 Schemas: Two-Way Shopify GraphQL 2026-07+ Compliance Connector ---


class ShopifyTaxMode(str, Enum):
    MANAGED_MODE = "managed_mode"
    MANUAL_OVERRIDES = "manual_overrides"


class ShopifySyncActionType(str, Enum):
    INVENTORY_ITEM_HSN = "inventory_item_hsn"
    METAFIELDS_GST = "metafields_gst"
    COLLECTION_ADD = "collection_add"
    COLLECTION_REMOVE = "collection_remove"
    PRICING_ADVISORY = "pricing_advisory"
    HSN_MANUAL_REVIEW = "hsn_manual_review"


class ShopifyVariantSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    product_id: str
    variant_id: str
    inventory_item_id: str
    sku: str
    title: str
    product_type: str = ""
    price_inr: Decimal = Field(..., ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    planned_discount_pct: Decimal = Field(
        default=Decimal("0.00"), ge=Decimal("-100.00"), le=Decimal("100.00")
    )
    monthly_units: int = Field(default=0, ge=0, le=10000000)
    current_hsn: str = ""
    current_collections: tuple[str, ...] = ()
    current_collection_ids: dict[str, str] = Field(default_factory=dict)
    current_metafields: dict[str, str] = Field(default_factory=dict)


class ShopifyComplianceDiffCard(BaseModel):
    model_config = ConfigDict(frozen=True)

    diff_id: str
    product_id: str
    variant_id: str
    inventory_item_id: str
    sku: str
    title: str
    action_type: ShopifySyncActionType
    safe_end_state: SafeEndState
    can_apply_via_api: bool
    current_hsn: str = ""
    proposed_hsn: str = ""
    current_gst_rate_pct: int | None = None
    legal_gst_rate_pct: int | None = None
    current_collection_handle: str = ""
    target_collection_handle: str = ""
    in_mrp_dead_zone: bool = False
    coupon_cliff_triggered: bool = False
    estimated_monthly_over_tax_leak: Decimal = Field(default=Decimal("0.00"))
    recommended_safe_mrp: Decimal | None = None
    graphql_mutation_name: str = ""
    graphql_query: str = ""
    graphql_variables: dict[str, Any] = Field(default_factory=dict)
    plain_english_title: str = ""
    plain_english_reason: str = ""
    plain_english_impact: str = ""


class ShopifyAuditRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    shop_domain: str = "lemon-apparel-studio.myshopify.com"
    api_version: str = "2026-07"
    tax_mode: ShopifyTaxMode = ShopifyTaxMode.MANAGED_MODE
    aato_inr: Decimal = Field(
        default=Decimal("15000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    seller_state: str = "MH"
    buyer_state: str = "KA"
    catalog_json: str = ""
    collection_registry: dict[str, Any] = Field(default_factory=dict)


class ShopifyAuditResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    shop_domain: str
    api_version: str
    tax_mode: ShopifyTaxMode
    managed_mode_tax_api_blocked: bool = True
    products_scanned: int = 0
    clean_skus_count: int = 0
    executable_diffs_count: int = 0
    advisory_or_hold_count: int = 0
    blocked_count: int = 0
    total_monthly_coupon_cliff_leak: Decimal = Field(default=Decimal("0.00"))
    diffs: tuple[ShopifyComplianceDiffCard, ...] = ()
    clean_skus: tuple[str, ...] = ()
    managed_mode_guide_steps: tuple[str, ...] = ()
    policy_1_2_1_notice: str = ""
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class ShopifyAppliedMutationRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    diff_id: str
    sku: str
    mutation_name: str
    status: str  # "simulated_ok" | "applied_live" | "rejected" | "failed"
    api_version: str
    endpoint_path: str
    detail: str


class ShopifyApplyDiffsRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    shop_domain: str = "lemon-apparel-studio.myshopify.com"
    api_version: str = "2026-07"
    tax_mode: ShopifyTaxMode = ShopifyTaxMode.MANAGED_MODE
    aato_inr: Decimal = Field(
        default=Decimal("15000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    seller_state: str = "MH"
    buyer_state: str = "KA"
    catalog_json: str
    collection_registry: dict[str, Any] = Field(default_factory=dict)
    approved_diff_ids: list[str] = Field(default_factory=list, max_length=200)
    explicit_founder_approval: bool = False
    execute_live: bool = False
    persist_audit: bool = True


class ShopifyApplyDiffsResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    shop_domain: str
    api_version: str
    mode: str  # "offline_simulation" | "live_shopify_2026_07" | "blocked"
    requested_count: int = 0
    applied_count: int = 0
    rejected_count: int = 0
    cost_inr: Decimal = Field(default=Decimal("0.00"))
    results: tuple[ShopifyAppliedMutationRecord, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    policy_1_2_1_notice: str = ""
    plain_english_summary: str = ""


# --- F09 Schemas: Official GSP API Bridge (GSTR-1/1A/2B/3B, IMS & Rule 26(1)) ---


class GSPAuthMode(str, Enum):
    DSC_CLASS3 = "dsc_class3"
    EVC_OTP = "evc_otp"


class IMSAction(str, Enum):
    ACCEPT = "accept"
    REJECT = "reject"
    PENDING = "pending"
    NO_ACTION = "no_action"


class IMSDocumentType(str, Enum):
    B2B_INVOICE = "b2b_invoice"
    DEBIT_NOTE = "debit_note"
    ORIGINAL_CREDIT_NOTE = "original_credit_note"
    RCM_INVOICE = "rcm_invoice"


class GSPReturnType(str, Enum):
    IMS_SAVE = "ims_save"
    GSTR1 = "gstr1"
    GSTR1A = "gstr1a"
    GSTR3B = "gstr3b"


class IMSInvoiceRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    ims_id: str = Field(..., min_length=1, max_length=64)
    supplier_gstin: str
    supplier_name: str = ""
    invoice_no: str
    invoice_date: date
    doc_type: IMSDocumentType = IMSDocumentType.B2B_INVOICE
    taxable_value: Decimal = Field(..., ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    cgst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    sgst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    igst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    books_matched: bool = True
    books_tax_expected: Decimal | None = Field(
        default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    sec_17_5_ineligible: bool = False
    action: IMSAction = IMSAction.NO_ACTION


class IMSProcessedItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    ims_id: str
    supplier_gstin: str
    supplier_name: str
    invoice_no: str
    doc_type: IMSDocumentType
    action: IMSAction
    effective_2b_status: str
    net_itc_impact: Decimal = Field(default=Decimal("0.00"))
    ineligible_sec_17_5_amount: Decimal = Field(default=Decimal("0.00"))
    warning: str = ""


class IMSRecomputeRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    recipient_gstin: str
    return_period: str
    as_of_date: date = Field(default_factory=default_today_ist)
    records: list[IMSInvoiceRecord] = Field(default_factory=list, max_length=500)


class IMSRecomputeResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    recipient_gstin: str
    return_period: str
    total_records: int = 0
    accepted_count: int = 0
    rejected_count: int = 0
    pending_count: int = 0
    no_action_risk_count: int = 0
    recomputed_2b_igst: Decimal = Field(default=Decimal("0.00"))
    recomputed_2b_cgst: Decimal = Field(default=Decimal("0.00"))
    recomputed_2b_sgst: Decimal = Field(default=Decimal("0.00"))
    recomputed_2b_net_itc: Decimal = Field(default=Decimal("0.00"))
    ims_rcm_igst: Decimal = Field(default=Decimal("0.00"))
    ims_rcm_cgst: Decimal = Field(default=Decimal("0.00"))
    ims_rcm_sgst: Decimal = Field(default=Decimal("0.00"))
    ims_rcm_total: Decimal = Field(default=Decimal("0.00"))
    table_4b2_igst_reversal: Decimal = Field(default=Decimal("0.00"))
    table_4b2_cgst_reversal: Decimal = Field(default=Decimal("0.00"))
    table_4b2_sgst_reversal: Decimal = Field(default=Decimal("0.00"))
    table_4b2_itc_reversal: Decimal = Field(default=Decimal("0.00"))
    table_4d1_ineligible_itc: Decimal = Field(default=Decimal("0.00"))
    table_4d1_igst: Decimal = Field(default=Decimal("0.00"))
    table_4d1_cgst: Decimal = Field(default=Decimal("0.00"))
    table_4d1_sgst: Decimal = Field(default=Decimal("0.00"))
    held_pending_itc: Decimal = Field(default=Decimal("0.00"))
    items: tuple[IMSProcessedItem, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class Rule26AuthRoutingResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    entity_type: EntityType
    requested_auth_mode: GSPAuthMode
    allowed_auth_modes: tuple[GSPAuthMode, ...]
    dsc_mandatory: bool
    nil_return_evc_exception: bool
    routing_valid: bool
    plain_english_guidance: str = ""


class GSTR3BCashUtilization(BaseModel):
    model_config = ConfigDict(frozen=True)

    output_igst: Decimal = Field(default=Decimal("0.00"))
    output_cgst: Decimal = Field(default=Decimal("0.00"))
    output_sgst: Decimal = Field(default=Decimal("0.00"))
    rcm_igst_cash_mandatory: Decimal = Field(default=Decimal("0.00"))
    rcm_cgst_cash_mandatory: Decimal = Field(default=Decimal("0.00"))
    rcm_sgst_cash_mandatory: Decimal = Field(default=Decimal("0.00"))
    itc_igst_available: Decimal = Field(default=Decimal("0.00"))
    itc_cgst_available: Decimal = Field(default=Decimal("0.00"))
    itc_sgst_available: Decimal = Field(default=Decimal("0.00"))
    itc_used_on_igst: Decimal = Field(default=Decimal("0.00"))
    itc_used_on_cgst: Decimal = Field(default=Decimal("0.00"))
    itc_used_on_sgst: Decimal = Field(default=Decimal("0.00"))
    cash_payable_igst: Decimal = Field(default=Decimal("0.00"))
    cash_payable_cgst: Decimal = Field(default=Decimal("0.00"))
    cash_payable_sgst: Decimal = Field(default=Decimal("0.00"))
    cash_payable_rcm_igst: Decimal = Field(default=Decimal("0.00"))
    total_cash_payable: Decimal = Field(default=Decimal("0.00"))
    closing_itc_igst: Decimal = Field(default=Decimal("0.00"))
    closing_itc_cgst: Decimal = Field(default=Decimal("0.00"))
    closing_itc_sgst: Decimal = Field(default=Decimal("0.00"))
    table_4a3_rcm_itc: Decimal = Field(default=Decimal("0.00"))
    table_4a5_eligible_itc: Decimal = Field(default=Decimal("0.00"))
    table_4b2_itc_reversal: Decimal = Field(default=Decimal("0.00"))
    table_4d1_ineligible_itc: Decimal = Field(default=Decimal("0.00"))
    opening_itc_igst: Decimal = Field(default=Decimal("0.00"))
    opening_itc_cgst: Decimal = Field(default=Decimal("0.00"))
    opening_itc_sgst: Decimal = Field(default=Decimal("0.00"))
    table_4a1_import_goods_itc: Decimal = Field(default=Decimal("0.00"))
    table_4a4_isd_itc: Decimal = Field(default=Decimal("0.00"))
    igst_itc_used_for_igst: Decimal = Field(default=Decimal("0.00"))
    igst_itc_used_for_cgst: Decimal = Field(default=Decimal("0.00"))
    igst_itc_used_for_sgst: Decimal = Field(default=Decimal("0.00"))
    cgst_itc_used_for_igst: Decimal = Field(default=Decimal("0.00"))
    cgst_itc_used_for_cgst: Decimal = Field(default=Decimal("0.00"))
    sgst_itc_used_for_igst: Decimal = Field(default=Decimal("0.00"))
    sgst_itc_used_for_sgst: Decimal = Field(default=Decimal("0.00"))


class GSPFilingPrepareRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    taxpayer_gstin: str = "27AABCL1234C1Z4"
    brand_name: str = "Lemon Apparel Studio Pvt. Ltd."
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    return_period: str = Field(default_factory=default_return_period)
    as_of_date: date = Field(default_factory=default_today_ist)
    aato_inr: Decimal = Field(
        default=Decimal("15000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    auth_mode: GSPAuthMode = GSPAuthMode.DSC_CLASS3
    gstr1_already_filed: bool = False
    gstr1a_already_filed: bool = False
    gstr3b_already_filed: bool = False
    outward_lines: list[GSPOutwardSupplyLine] = Field(default_factory=list, max_length=50000)
    late_adjustments: list[GSPOutwardSupplyLine] = Field(default_factory=list, max_length=200)
    rcm_taxable_value: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    rcm_igst: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    rcm_cgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    rcm_sgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    opening_itc_igst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    opening_itc_cgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    opening_itc_sgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    import_goods_itc_igst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    import_goods_itc_cess: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    isd_itc_igst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    isd_itc_cgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    isd_itc_sgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    direct_gstr2b_itc_igst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    direct_gstr2b_itc_cgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    direct_gstr2b_itc_sgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    direct_gstr2b_rev_igst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    direct_gstr2b_rev_cgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    direct_gstr2b_rev_sgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    direct_gstr2b_inelig_igst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    direct_gstr2b_inelig_cgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    direct_gstr2b_inelig_sgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    export_zero_rated_taxable: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    export_zero_rated_igst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    nil_exempt_taxable: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    non_gst_taxable: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    cancelled_doc_nos: list[str] = Field(default_factory=list, max_length=10000)
    ims_records: list[IMSInvoiceRecord] = Field(default_factory=list, max_length=500)
    claimed_itc_override: Decimal | None = Field(
        default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )


class GSPFilingPrepareResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    taxpayer_gstin: str
    return_period: str
    is_nil_return: bool = False
    gstr1_already_filed: bool = False
    gstr3b_already_filed: bool = False
    auth_routing: Rule26AuthRoutingResult
    ims_summary: IMSRecomputeResult
    gstr1_payload: dict[str, Any] = Field(default_factory=dict)
    gstr1a_required: bool = False
    gstr1a_payload: dict[str, Any] | None = None
    gstr3b_payload: dict[str, Any] = Field(default_factory=dict)
    gstr3b_utilization: GSTR3BCashUtilization
    gstr3b_table3_1_hard_locked: bool = True
    rule_88d_compliant: bool = True
    gsp_compliance_note: str = ""
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class OpeningCreditLedgerRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    company_id: str = "default"
    return_period: str = ""
    opening_itc_igst: Decimal = Field(default=Decimal("0.00"))
    opening_itc_cgst: Decimal = Field(default=Decimal("0.00"))
    opening_itc_sgst: Decimal = Field(default=Decimal("0.00"))
    updated_at: str = ""


class OpeningCreditLedgerUpdateRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    company_id: str | None = None
    opening_itc_igst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    opening_itc_cgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    opening_itc_sgst: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)


class UnifiedFilingPrepareRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    company_id: str | None = None
    as_of_date: date | None = None
    auth_mode: GSPAuthMode | None = None
    opening_itc_igst: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    opening_itc_cgst: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    opening_itc_sgst: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    persist_opening_itc: bool = False
    ims_records: list[IMSInvoiceRecord] | None = None
    late_adjustments: list[GSPOutwardSupplyLine] = Field(default_factory=list, max_length=500)
    gstr1_already_filed: bool = False
    gstr1a_already_filed: bool = False
    gstr3b_already_filed: bool = False
    claimed_itc_override: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    carry_forward_bill_ids: list[str] = Field(default_factory=list, max_length=500)


class GSPSubmitRequest(GSPFilingPrepareRequest):
    model_config = ConfigDict(frozen=True)

    return_type: GSPReturnType = GSPReturnType.GSTR3B
    explicit_founder_approval: bool = False
    execute_live: bool = False
    persist_audit: bool = True


class GSPSubmitResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    return_type: GSPReturnType
    taxpayer_gstin: str
    return_period: str
    auth_mode: GSPAuthMode
    mode: str  # "offline_gsp_sandbox" | "live_gsp_api" | "blocked"
    arn_or_reference_id: str = ""
    gsp_provider_host: str = ""
    cost_inr: Decimal = Field(default=Decimal("0.00"))
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    payload_preview: dict[str, Any] = Field(default_factory=dict)
    plain_english_summary: str = ""


# --- F10 Schemas: Compliance Calendar, Regulatory Alert Feed & Honest Govt Schemes ---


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


# --- F11 Schemas: Connected Banking Recon & Salaried 2-GSTP Pod Workbench ---


class BankRailType(str, Enum):
    CSV_STATEMENT_UPLOAD = "csv_statement_upload"
    CORPORATE_CONNECTED_BANKING_WEBHOOK = "corporate_connected_banking_webhook"
    RBI_ACCOUNT_AGGREGATOR_FIU = "rbi_account_aggregator_fiu"


class BankMatchStatus(str, Enum):
    MATCHED_RAZORPAY_PAYOUT = "matched_razorpay_payout"
    MATCHED_COD_REMITTANCE = "matched_cod_remittance"
    MATCHED_VENDOR_BILL = "matched_vendor_bill"
    MATCHED_TAX_CHALLAN = "matched_tax_challan"
    BANK_CHARGES_WITH_GST = "bank_charges_with_gst"
    BANK_CHARGES_UNVERIFIED_ITC = "bank_charges_unverified_itc"
    CLASSIFIED_OWNER_DRAWINGS = "classified_owner_drawings"
    CLASSIFIED_VENDOR_PAYMENT = "classified_vendor_payment"
    UTR_AMOUNT_MISMATCH = "utr_amount_mismatch"
    UNMATCHED_SUSPENSE = "unmatched_suspense"


class BillingSurface(str, Enum):
    SHOPIFY_EMBEDDED_APP = "shopify_embedded_app"
    DIRECT_WEB_B2B = "direct_web_b2b"


class BillingRail(str, Enum):
    SHOPIFY_BILLING_API = "shopify_billing_api"
    RAZORPAY_DIRECT_INR = "razorpay_direct_inr"


class PlanTier(str, Enum):
    TIER_1_SAAS = "tier_1_saas"
    TIER_2_MANAGED = "tier_2_managed"
    TIER_2_PLUS_ROC = "tier_2_plus_roc"
    TIER_2_SCALE = "tier_2_scale"


class PodTaskType(str, Enum):
    MONTHLY_BOOKKEEPING_BANK_RECON = "monthly_bookkeeping_bank_recon"
    GST_RETURN_PREP_GSTR1_3B = "gst_return_prep_gstr1_3b"
    IMS_VENDOR_RECONCILIATION = "ims_vendor_reconciliation"
    TDS_194C_26Q_PREP = "tds_194c_26q_prep"
    REG01_DOC_PREFLIGHT_ASSIST = "reg01_doc_preflight_assist"
    STATUTORY_AUDIT_SIGNOFF = "statutory_audit_signoff"
    UDIN_CERTIFICATE = "udin_certificate"
    ROC_FORM_ATTESTATION = "roc_form_attestation"
    GST_DSC_PROXY_SIGNING = "gst_dsc_proxy_signing"
    MARKETPLACE_STAR_RATING_OR_COMMISSION = "marketplace_star_rating_or_commission"


class BankStatementRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    txn_id: str = Field(..., min_length=1, max_length=64)
    txn_date: date
    narration: str = ""
    utr: str = ""
    debit: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    credit: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    balance: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)


class ExpectedBankFlow(BaseModel):
    model_config = ConfigDict(frozen=True)

    flow_id: str = Field(..., min_length=1, max_length=64)
    flow_kind: str = "razorpay_payout"  # razorpay_payout | cod_remittance | vendor_bill | tax_challan
    direction: str = "credit"  # credit | debit
    utr: str = ""
    reference: str = ""
    party_name: str = ""
    expected_amount: Decimal = Field(..., ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    expected_date: date | None = None


class BankSuspenseResolution(BaseModel):
    model_config = ConfigDict(frozen=True)

    txn_id: str = Field(..., min_length=1, max_length=64)
    classification: str = "owner_drawings"  # owner_drawings | vendor_payment | bank_charges
    note: str = ""


class BankGstr2bInvoice(BaseModel):
    model_config = ConfigDict(frozen=True)

    invoice_no: str = Field(..., min_length=1, max_length=64)
    bank_gstin: str = ""
    invoice_date: date | None = None
    taxable_value: Decimal = Field(
        default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    gst_amount: Decimal = Field(..., ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    reference: str = ""


class BankReconRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_name: str = "Lemon Apparel Studio Pvt. Ltd."
    bank_name: str = "HDFC Bank"
    account_masked: str = "XXXXXX4821"
    rail: BankRailType = BankRailType.CSV_STATEMENT_UPLOAD
    opening_balance: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    closing_balance: Decimal | None = Field(
        default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    statement_csv: str = ""
    rows: list[BankStatementRow] = Field(default_factory=list, max_length=2000)
    expected_flows: list[ExpectedBankFlow] = Field(default_factory=list, max_length=2000)
    resolutions: list[BankSuspenseResolution] = Field(default_factory=list, max_length=500)
    bank_gstr2b_invoices: list[BankGstr2bInvoice] = Field(default_factory=list, max_length=500)
    provider_host: str = "api.decentro.tech"
    execute_live: bool = False
    persist_audit: bool = True


class BankMatchLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    txn_id: str
    txn_date: date
    narration: str
    utr: str
    debit: Decimal = Field(default=Decimal("0.00"))
    credit: Decimal = Field(default=Decimal("0.00"))
    balance: Decimal | None = None
    status: BankMatchStatus
    matched_flow_id: str = ""
    ledger_account: str = ""
    gst_itc_recovered: Decimal = Field(default=Decimal("0.00"))
    unverified_gst_itc: Decimal = Field(default=Decimal("0.00"))
    plain_english_note: str = ""


class BankReconResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    brand_name: str
    bank_name: str
    rail: BankRailType
    banking_mode: str = "offline_csv_parser"
    provider_host: str = ""
    rows_processed: int = 0
    matched_count: int = 0
    unmatched_suspense_count: int = 0
    missing_expected_credits_count: int = 0
    total_credits_inr: Decimal = Field(default=Decimal("0.00"))
    total_debits_inr: Decimal = Field(default=Decimal("0.00"))
    matched_inflows_inr: Decimal = Field(default=Decimal("0.00"))
    matched_outflows_inr: Decimal = Field(default=Decimal("0.00"))
    unmatched_suspense_inr: Decimal = Field(default=Decimal("0.00"))
    missing_expected_credits_inr: Decimal = Field(default=Decimal("0.00"))
    bank_fee_gst_itc_inr: Decimal = Field(default=Decimal("0.00"))
    bank_fee_unverified_gst_itc_inr: Decimal = Field(default=Decimal("0.00"))
    computed_closing_balance: Decimal = Field(default=Decimal("0.00"))
    vouchers_posted: int = 0
    books_balanced: bool = True
    lines: tuple[BankMatchLine, ...] = ()
    missing_flows: tuple[ExpectedBankFlow, ...] = ()
    trial_balance: tuple[Posting, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class Policy121CheckRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    surface: BillingSurface = BillingSurface.SHOPIFY_EMBEDDED_APP
    plan_tier: PlanTier = PlanTier.TIER_1_SAAS
    billing_rail: BillingRail = BillingRail.SHOPIFY_BILLING_API
    plan_price_inr: Decimal = Field(
        default=Decimal("1499.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    has_external_razorpay_link: bool = False
    gates_app_features_on_tier2: bool = False
    shopify_partner_under_1m_usd: bool = True


class Policy121CheckResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    compliant: bool
    surface: BillingSurface
    plan_tier: PlanTier
    billing_rail: BillingRail
    billing_fee_rate_pct: Decimal = Field(default=Decimal("0.00"))
    estimated_billing_fee_inr: Decimal = Field(default=Decimal("0.00"))
    gst_treatment: str = ""
    violations: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class PodBrandWorkItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_id: str = Field(..., min_length=1, max_length=32)
    brand_name: str = Field(..., min_length=1, max_length=200)
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    assigned_gstp: str = ""
    stage_status: str = ""
    unmatched_bank_suspense_inr: Decimal = Field(
        default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    ims_risk_count: int = Field(default=0, ge=0, le=1000)
    director_dsc_pending: bool = False
    escalate_to_ca: bool = False


class GSTPPodRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    pod_name: str = "Jaipur Pod #1 (2-GSTP + 1 Jr + 0.25 QA)"
    standard_tier2_brands: int = Field(default=32, ge=0, le=500)
    scale_multistate_brands: int = Field(default=0, ge=0, le=500)
    tier2_monthly_price_inr: Decimal = Field(
        default=Decimal("5999.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
    )
    assigned_tasks: list[PodTaskType] = Field(
        default_factory=lambda: [
            PodTaskType.MONTHLY_BOOKKEEPING_BANK_RECON,
            PodTaskType.GST_RETURN_PREP_GSTR1_3B,
            PodTaskType.IMS_VENDOR_RECONCILIATION,
            PodTaskType.TDS_194C_26Q_PREP,
        ],
        max_length=20,
    )
    brand_queue: list[PodBrandWorkItem] = Field(default_factory=list, max_length=200)


class GSTPPodEconomics(BaseModel):
    model_config = ConfigDict(frozen=True)

    total_brands: int = 0
    pods_allocated: int = 1
    staffing_stage: str = ""
    gstp_headcount: int = 1
    junior_bookkeeper_headcount: int = 0
    sr_qa_fte: Decimal = Field(default=Decimal("0.00"))
    loaded_pod_payroll_inr: Decimal = Field(default=Decimal("0.00"))
    required_crunch_hours: Decimal = Field(default=Decimal("0.00"))
    available_crunch_hours: Decimal = Field(default=Decimal("0.00"))
    crunch_utilization_pct: Decimal = Field(default=Decimal("0.00"))
    tier2_price_inr: Decimal = Field(default=Decimal("0.00"))
    billing_fee_per_brand_inr: Decimal = Field(default=Decimal("0.00"))
    tech_cogs_per_brand_inr: Decimal = Field(default=Decimal("0.00"))
    labor_cogs_per_brand_inr: Decimal = Field(default=Decimal("0.00"))
    support_cogs_per_brand_inr: Decimal = Field(default=Decimal("0.00"))
    total_cogs_per_brand_inr: Decimal = Field(default=Decimal("0.00"))
    gross_profit_per_brand_inr: Decimal = Field(default=Decimal("0.00"))
    gross_margin_pct: Decimal = Field(default=Decimal("0.00"))


class GSTPPodTaskAuditItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    task: PodTaskType
    allowed_in_gstp_pod: bool
    statutory_authority: str
    escalation_target: str
    plain_english_reason: str


class GSTPPodResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    pod_name: str
    economics: GSTPPodEconomics
    task_audits: tuple[GSTPPodTaskAuditItem, ...] = ()
    brand_queue: tuple[PodBrandWorkItem, ...] = ()
    blocked_tasks_count: int = 0
    pending_action_brands_count: int = 0
    ca_escalated_brands_count: int = 0
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


# --- F12 Schemas: Multi-Channel, Quick-Commerce, ISD GSTR-6 & E-Invoicing ---


class SalesChannel(str, Enum):
    AMAZON_IN = "amazon_in"
    FLIPKART = "flipkart"
    BLINKIT_B2B_PO = "blinkit_b2b_po"
    ZEPTO_B2B_PO = "zepto_b2b_po"
    MYNTRA = "myntra"
    MEESHO = "meesho"
    WAREHOUSE_STOCK_TRANSFER = "warehouse_stock_transfer"


class ChannelOperatingModel(str, Enum):
    ECO_MARKETPLACE = "eco_marketplace"
    B2B_OUTRIGHT_PO = "b2b_outright_po"


class ISDDistributionMethod(str, Enum):
    ISD_GSTR6 = "isd_gstr6"
    REGULAR_CROSS_CHARGE_INVOICE = "regular_cross_charge_invoice"


class EInvoiceDocType(str, Enum):
    INV = "INV"
    CRN = "CRN"
    DBN = "DBN"


class EInvoiceSupplyCategory(str, Enum):
    B2B = "B2B"
    EXPORT_LUT = "EXPWOP"
    EXPORT_WITH_TAX = "EXPWP"
    STOCK_TRANSFER = "STF"
    B2C = "B2C"


class MultiChannelOrderLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    line_id: str = Field(..., min_length=1, max_length=64)
    channel: SalesChannel
    operating_model: ChannelOperatingModel
    is_stock_transfer: bool = False
    dispatch_warehouse_state: str = Field(..., min_length=2, max_length=40)
    buyer_state: str = Field(..., min_length=2, max_length=40)
    buyer_gstin: str = ""
    gross_taxable_value: Decimal = Field(..., ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    returns_taxable_value: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    net_gst_amount: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    commission_fee: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    commission_gst: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    reported_tcs_deducted: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    reported_tds_194o_deducted: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    po_short_receipt_deduction: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    net_payout_received: Decimal = Field(
        default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    irn_generated: bool = False
    reference: str = ""


class MultiChannelReconRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_name: str = Field(
        default="Lemon Apparel Studio Pvt. Ltd.", min_length=1, max_length=200
    )
    return_period: str = Field(default_factory=default_return_period, min_length=6, max_length=6)
    recon_date: date = Field(
        default_factory=default_today_ist, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
    aato_inr: Decimal = Field(
        default=Decimal("65000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    ever_crossed_5cr_since_2017: bool = True
    registered_state_gstins: dict[str, str] = Field(default_factory=dict)
    lines: list[MultiChannelOrderLine] = Field(default_factory=list, max_length=500)
    persist_audit: bool = True


class ChannelLineAuditResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    line_id: str
    channel: SalesChannel
    operating_model: ChannelOperatingModel
    is_stock_transfer: bool
    dispatch_warehouse_state: str
    buyer_state: str
    warehouse_gstin_registered: bool
    supply_type: TaxSupplyType
    net_taxable_value: Decimal = Field(default=Decimal("0.00"))
    net_gst_amount: Decimal = Field(default=Decimal("0.00"))
    statutory_tcs_rate_pct: Decimal = Field(default=Decimal("0.00"))
    statutory_tcs_amount: Decimal = Field(default=Decimal("0.00"))
    reported_tcs_deducted: Decimal = Field(default=Decimal("0.00"))
    tcs_variance: Decimal = Field(default=Decimal("0.00"))
    po_short_receipt_deduction: Decimal = Field(default=Decimal("0.00"))
    expected_net_payout: Decimal = Field(default=Decimal("0.00"))
    net_payout_received: Decimal = Field(default=Decimal("0.00"))
    payout_diff: Decimal = Field(default=Decimal("0.00"))
    line_state: SafeEndState
    plain_english_note: str = ""


class MultiChannelReconResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    brand_name: str
    return_period: str
    lines_processed: int = 0
    total_gross_sales_inr: Decimal = Field(default=Decimal("0.00"))
    total_returns_inr: Decimal = Field(default=Decimal("0.00"))
    net_sales_revenue_inr: Decimal = Field(default=Decimal("0.00"))
    stock_transfer_value_inr: Decimal = Field(default=Decimal("0.00"))
    total_output_gst_inr: Decimal = Field(default=Decimal("0.00"))
    total_statutory_tcs_inr: Decimal = Field(default=Decimal("0.00"))
    tcs_cgst_inr: Decimal = Field(default=Decimal("0.00"))
    tcs_sgst_inr: Decimal = Field(default=Decimal("0.00"))
    tcs_igst_inr: Decimal = Field(default=Decimal("0.00"))
    total_reported_tcs_inr: Decimal = Field(default=Decimal("0.00"))
    total_reported_tds_194o_inr: Decimal = Field(default=Decimal("0.00"))
    tcs_variance_inr: Decimal = Field(default=Decimal("0.00"))
    total_commission_expense_inr: Decimal = Field(default=Decimal("0.00"))
    total_commission_gst_itc_inr: Decimal = Field(default=Decimal("0.00"))
    total_po_short_receipt_inr: Decimal = Field(default=Decimal("0.00"))
    total_net_payout_received_inr: Decimal = Field(default=Decimal("0.00"))
    unregistered_warehouse_states: tuple[str, ...] = ()
    vouchers_posted: int = 0
    books_balanced: bool = True
    line_results: tuple[ChannelLineAuditResult, ...] = ()
    trial_balance: tuple[Posting, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class ISDRecipientBranch(BaseModel):
    model_config = ConfigDict(frozen=True)

    state_code: str = Field(..., min_length=2, max_length=40)
    gstin: str = Field(..., min_length=15, max_length=15)
    prior_fy_turnover_inr: Decimal = Field(..., ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)


class ISDServiceBill(BaseModel):
    model_config = ConfigDict(frozen=True)

    bill_id: str = Field(..., min_length=1, max_length=64)
    vendor_name: str = Field(..., min_length=1, max_length=200)
    vendor_state: str = Field(default="MH", min_length=2, max_length=40)
    igst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    cgst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    sgst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    is_third_party_common_service: bool = True
    sec_17_5_ineligible: bool = False
    attributable_branch_gstin: str = ""


class ISDGstr6Request(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_name: str = Field(
        default="Lemon Apparel Studio Pvt. Ltd.", min_length=1, max_length=200
    )
    isd_gstin: str = Field(default="27AABCL1234C2Z3", min_length=15, max_length=15)
    return_period: str = Field(default_factory=default_return_period, min_length=6, max_length=6)
    as_of_date: date = Field(
        default_factory=default_today_ist, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
    attempted_method: ISDDistributionMethod = ISDDistributionMethod.ISD_GSTR6
    recipient_branches: list[ISDRecipientBranch] = Field(
        default_factory=list, max_length=40
    )
    service_bills: list[ISDServiceBill] = Field(default_factory=list, max_length=300)
    persist_audit: bool = True


class ISDBranchAllocation(BaseModel):
    model_config = ConfigDict(frozen=True)

    state_code: str
    gstin: str
    prior_fy_turnover_inr: Decimal = Field(default=Decimal("0.00"))
    turnover_share_pct: Decimal = Field(default=Decimal("0.00"))
    eligible_igst: Decimal = Field(default=Decimal("0.00"))
    eligible_cgst: Decimal = Field(default=Decimal("0.00"))
    eligible_sgst: Decimal = Field(default=Decimal("0.00"))
    eligible_total: Decimal = Field(default=Decimal("0.00"))
    ineligible_igst: Decimal = Field(default=Decimal("0.00"))
    ineligible_cgst: Decimal = Field(default=Decimal("0.00"))
    ineligible_sgst: Decimal = Field(default=Decimal("0.00"))
    ineligible_total: Decimal = Field(default=Decimal("0.00"))


class ISDGstr6Result(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    brand_name: str
    isd_gstin: str
    isd_state: str = ""
    return_period: str
    gstr6_due_date: date | None = None
    attempted_method: ISDDistributionMethod
    total_eligible_input_itc: Decimal = Field(default=Decimal("0.00"))
    total_ineligible_input_itc: Decimal = Field(default=Decimal("0.00"))
    total_distributed_eligible_itc: Decimal = Field(default=Decimal("0.00"))
    total_distributed_ineligible_itc: Decimal = Field(default=Decimal("0.00"))
    allocation_balanced: bool = True
    branch_allocations: tuple[ISDBranchAllocation, ...] = ()
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class EInvoiceLineItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    description: str = Field(..., min_length=1, max_length=300)
    hsn_code: str = Field(..., min_length=1, max_length=12)
    quantity: Decimal = Field(..., ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    unit: str = Field(default="PCS", min_length=2, max_length=8)
    taxable_value: Decimal = Field(..., ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    gst_rate_pct: Decimal = Field(
        default=Decimal("5.00"), ge=Decimal("0.00"), le=Decimal("40.00")
    )
    cgst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    sgst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    igst: Decimal = Field(default=Decimal("0.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    unit_price: Decimal | None = Field(default=None, ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)
    discount: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    cess_rate_pct: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=Decimal("400.00"))
    cess_amt: Decimal = Field(default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY)


class EInvoicePreFlightRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    brand_name: str = Field(
        default="Lemon Apparel Studio Pvt. Ltd.", min_length=1, max_length=200
    )
    supplier_gstin: str = Field(default="27AABCL1234C1Z4", min_length=15, max_length=15)
    supplier_state: str = Field(default="MH", min_length=2, max_length=40)
    buyer_name: str = Field(..., min_length=1, max_length=200)
    buyer_gstin: str = ""
    buyer_state: str = Field(default="KA", min_length=2, max_length=40)
    is_b2c: bool = False
    supply_category: EInvoiceSupplyCategory = EInvoiceSupplyCategory.B2B
    doc_type: EInvoiceDocType = EInvoiceDocType.INV
    doc_no: str = Field(..., min_length=1, max_length=32)
    doc_date: date = Field(
        default_factory=default_today_ist, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
    as_of_date: date = Field(
        default_factory=default_today_ist, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
    current_fy_aato_inr: Decimal = Field(
        default=Decimal("65000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    max_prior_fy_aato_since_2017_inr: Decimal = Field(
        default=Decimal("58000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    supplier_trade_name: str = Field(default="", max_length=100)
    supplier_addr1: str = Field(default="", max_length=100)
    supplier_addr2: str = Field(default="", max_length=100)
    supplier_loc: str = Field(default="", max_length=100)
    supplier_pin: str = Field(default="", max_length=10)
    buyer_trade_name: str = Field(default="", max_length=100)
    buyer_addr1: str = Field(default="", max_length=100)
    buyer_addr2: str = Field(default="", max_length=100)
    buyer_loc: str = Field(default="", max_length=100)
    buyer_pin: str = Field(default="", max_length=10)
    reverse_charge: bool = False
    items: list[EInvoiceLineItem] = Field(default_factory=list, max_length=200)
    persist_audit: bool = True


class EInvoicePreFlightResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    einvoice_mandatory: bool = False
    applicable_for_this_doc: bool = False
    max_historical_aato_inr: Decimal = Field(default=Decimal("0.00"))
    invoice_age_days: int = 0
    irp_30day_window_enforced: bool = False
    is_live_irp_registered: bool = False
    irn_status_label: str = "Pre-Flight Preview — Upload to NIC IRP"
    used_default_address_placeholders: bool = False
    irn_preview: str = ""
    fin_year: str = ""
    nic_schema_payload: dict[str, Any] = Field(default_factory=dict)
    signed_qr_payload_preview: str = ""
    mode: str = "preflight_preview_upload_to_nic_irp"
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


class AmazonMTRRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    row_number: int
    report_segment: str = "B2C"
    seller_gstin: str = ""
    invoice_number: str = ""
    invoice_date: date
    transaction_type: str = "shipment"
    order_id: str = ""
    order_date: date | None = None
    shipment_id: str = ""
    sku: str = ""
    hsn_code: str = ""
    quantity: Decimal = Field(default=Decimal("0"))
    warehouse_id: str = ""
    ship_from_state: str = ""
    ship_to_state: str = ""
    buyer_gstin: str = ""
    taxable_value: Decimal = Field(default=Decimal("0.00"))
    cgst: Decimal = Field(default=Decimal("0.00"))
    sgst: Decimal = Field(default=Decimal("0.00"))
    igst: Decimal = Field(default=Decimal("0.00"))
    cess: Decimal = Field(default=Decimal("0.00"))
    total_tax: Decimal = Field(default=Decimal("0.00"))
    invoice_amount: Decimal = Field(default=Decimal("0.00"))
    tcs_amount: Decimal = Field(default=Decimal("0.00"))
    credit_note_no: str = ""


class AmazonMTRParseResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    detected_segment: str = "B2C"
    rows: tuple[AmazonMTRRow, ...] = ()
    b2b_row_count: int = 0
    b2c_row_count: int = 0
    shipment_rows: int = 0
    refund_rows: int = 0
    cancelled_rows_skipped: int = 0
    free_replacement_rows_skipped: int = 0
    gross_taxable_value: Decimal = Field(default=Decimal("0.00"))
    returns_taxable_value: Decimal = Field(default=Decimal("0.00"))
    net_taxable_value: Decimal = Field(default=Decimal("0.00"))
    net_cgst: Decimal = Field(default=Decimal("0.00"))
    net_sgst: Decimal = Field(default=Decimal("0.00"))
    net_igst: Decimal = Field(default=Decimal("0.00"))
    net_cess: Decimal = Field(default=Decimal("0.00"))
    net_total_tax: Decimal = Field(default=Decimal("0.00"))
    tcs_reported_in_mtr: Decimal = Field(default=Decimal("0.00"))
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()


class AmazonSettlementRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    row_number: int
    settlement_id: str = ""
    transaction_type: str = ""
    order_id: str = ""
    sku: str = ""
    posted_date: date | None = None
    amount_type: str = ""
    amount_description: str = ""
    amount: Decimal = Field(default=Decimal("0.00"))
    category: str = "other"


class AmazonSettlementParseResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    format_detected: str = "v2_flat_file"
    settlement_id: str = ""
    deposit_date: date | None = None
    settlement_start_date: date | None = None
    settlement_end_date: date | None = None
    currency: str = "INR"
    rows: tuple[AmazonSettlementRow, ...] = ()
    gross_product_sales: Decimal = Field(default=Decimal("0.00"))
    refund_product_sales: Decimal = Field(default=Decimal("0.00"))
    net_product_sales: Decimal = Field(default=Decimal("0.00"))
    net_gst_collected: Decimal = Field(default=Decimal("0.00"))
    commission_and_selling_fees: Decimal = Field(default=Decimal("0.00"))
    commission_gst: Decimal = Field(default=Decimal("0.00"))
    tcs_cgst: Decimal = Field(default=Decimal("0.00"))
    tcs_sgst: Decimal = Field(default=Decimal("0.00"))
    tcs_igst: Decimal = Field(default=Decimal("0.00"))
    tcs_deducted: Decimal = Field(default=Decimal("0.00"))
    tds_194o_deducted: Decimal = Field(default=Decimal("0.00"))
    other_adjustments: Decimal = Field(default=Decimal("0.00"))
    header_total_amount: Decimal | None = None
    net_payout_amount: Decimal = Field(default=Decimal("0.00"))
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()


class FlipkartSalesRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    row_number: int
    seller_gstin: str = ""
    order_id: str = ""
    order_item_id: str = ""
    invoice_number: str = ""
    invoice_date: date
    order_date: date | None = None
    event_type: str = "sale"
    event_sub_type: str = ""
    sku: str = ""
    fsn: str = ""
    hsn_code: str = ""
    quantity: Decimal = Field(default=Decimal("0"))
    ship_from_state: str = ""
    delivery_state: str = ""
    buyer_gstin: str = ""
    taxable_value: Decimal = Field(default=Decimal("0.00"))
    cgst: Decimal = Field(default=Decimal("0.00"))
    sgst: Decimal = Field(default=Decimal("0.00"))
    igst: Decimal = Field(default=Decimal("0.00"))
    cess: Decimal = Field(default=Decimal("0.00"))
    total_tax: Decimal = Field(default=Decimal("0.00"))
    final_invoice_amount: Decimal = Field(default=Decimal("0.00"))
    tcs_cgst: Decimal = Field(default=Decimal("0.00"))
    tcs_sgst: Decimal = Field(default=Decimal("0.00"))
    tcs_igst: Decimal = Field(default=Decimal("0.00"))
    tcs_total: Decimal = Field(default=Decimal("0.00"))
    tds_194o_amount: Decimal = Field(default=Decimal("0.00"))
    marketplace_fee: Decimal = Field(default=Decimal("0.00"))
    marketplace_fee_gst: Decimal = Field(default=Decimal("0.00"))
    bank_settlement_value: Decimal | None = None


class FlipkartSalesParseResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    rows: tuple[FlipkartSalesRow, ...] = ()
    sale_rows: int = 0
    return_rows: int = 0
    cancelled_rows_skipped: int = 0
    b2b_row_count: int = 0
    b2c_row_count: int = 0
    gross_taxable_value: Decimal = Field(default=Decimal("0.00"))
    returns_taxable_value: Decimal = Field(default=Decimal("0.00"))
    net_taxable_value: Decimal = Field(default=Decimal("0.00"))
    net_cgst: Decimal = Field(default=Decimal("0.00"))
    net_sgst: Decimal = Field(default=Decimal("0.00"))
    net_igst: Decimal = Field(default=Decimal("0.00"))
    net_cess: Decimal = Field(default=Decimal("0.00"))
    net_total_tax: Decimal = Field(default=Decimal("0.00"))
    tcs_cgst: Decimal = Field(default=Decimal("0.00"))
    tcs_sgst: Decimal = Field(default=Decimal("0.00"))
    tcs_igst: Decimal = Field(default=Decimal("0.00"))
    tcs_total: Decimal = Field(default=Decimal("0.00"))
    tds_194o_total: Decimal = Field(default=Decimal("0.00"))
    marketplace_fee_total: Decimal = Field(default=Decimal("0.00"))
    marketplace_fee_gst_total: Decimal = Field(default=Decimal("0.00"))
    bank_settlement_total: Decimal = Field(default=Decimal("0.00"))
    has_settlement_columns: bool = False
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()


class FlipkartSettlementRow(BaseModel):
    model_config = ConfigDict(frozen=True)

    row_number: int
    neft_id: str = ""
    payment_date: date | None = None
    order_id: str = ""
    order_item_id: str = ""
    order_item_value: Decimal = Field(default=Decimal("0.00"))
    marketplace_fee: Decimal = Field(default=Decimal("0.00"))
    marketplace_fee_gst: Decimal = Field(default=Decimal("0.00"))
    tcs_cgst: Decimal = Field(default=Decimal("0.00"))
    tcs_sgst: Decimal = Field(default=Decimal("0.00"))
    tcs_igst: Decimal = Field(default=Decimal("0.00"))
    tcs_total: Decimal = Field(default=Decimal("0.00"))
    tds_194o: Decimal = Field(default=Decimal("0.00"))
    bank_settlement_value: Decimal = Field(default=Decimal("0.00"))


class FlipkartSettlementParseResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    rows: tuple[FlipkartSettlementRow, ...] = ()
    total_marketplace_fee: Decimal = Field(default=Decimal("0.00"))
    total_marketplace_fee_gst: Decimal = Field(default=Decimal("0.00"))
    total_tcs: Decimal = Field(default=Decimal("0.00"))
    total_tds_194o: Decimal = Field(default=Decimal("0.00"))
    total_bank_settlement: Decimal = Field(default=Decimal("0.00"))
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()


class MarketplaceCSVImportRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    channel: SalesChannel
    tax_report_csv: str = Field(..., min_length=1)
    settlement_csv: str = ""
    brand_name: str = Field(
        default="Lemon Apparel Studio Pvt. Ltd.", min_length=1, max_length=200
    )
    return_period: str = Field(default_factory=default_return_period, min_length=6, max_length=6)
    recon_date: date = Field(
        default_factory=default_today_ist, ge=date(2017, 7, 1), le=date(2100, 12, 31)
    )
    aato_inr: Decimal = Field(
        default=Decimal("65000000.00"), ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY
    )
    ever_crossed_5cr_since_2017: bool = True
    registered_state_gstins: dict[str, str] = Field(default_factory=dict)
    default_dispatch_state: str = ""
    reconcile: bool = True
    persist_audit: bool = False


class MarketplaceCSVImportResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    channel: SalesChannel
    rows_parsed: int = 0
    lines_generated: tuple[MultiChannelOrderLine, ...] = ()
    parse_summary: dict[str, Any] = Field(default_factory=dict)
    reconciliation: MultiChannelReconResult | None = None
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""


# --- F13 Schemas: ROC Compliance Data Room, DIR-3 KYC & 0%-Commission CA/CS Handoff ---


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


# --- Sprint B2 Schemas: 1-Click Complete CA Audit Pack (.zip) ---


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


# --- Gmail Invoice Connector Schemas (Composio 1-Click Multi-Gmail Sync) ---


class GmailAccountInfo(BaseModel):
    model_config = ConfigDict(frozen=True)

    connected_account_id: str
    email_address: str = ""
    alias: str = ""
    status: str = "ACTIVE"


class GmailConnectionStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    configured: bool
    connected: bool
    mode: str
    provider: str = "composio"
    user_id: str
    connected_account_id: str = ""
    email_address: str = ""
    connected_accounts: tuple[GmailAccountInfo, ...] = ()
    connected_accounts_count: int = 0
    auth_config_id: str = ""
    synced_emails_count: int = 0
    last_sync_at: str = ""
    plain_english_status: str
    setup_steps: tuple[str, ...] = ()


class GmailConnectRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    user_id: str = Field(default="", max_length=120)
    callback_url: str = Field(default="", max_length=500)
    alias: str = Field(default="", max_length=64)


class GmailConnectResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    mode: str
    redirect_url: str = ""
    connected_account_id: str = ""
    expires_at: str = ""
    auth_config_id: str = ""
    plain_english_message: str
    setup_steps: tuple[str, ...] = ()


class GmailDisconnectResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    connected_account_id: str
    disconnected: bool
    plain_english_message: str


class GmailSyncRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    days_back: int = Field(default=30, ge=1, le=365)
    max_emails: int = Field(default=15, ge=1, le=25)
    custom_query: str = Field(default="", max_length=300)
    connected_account_ids: list[str] = Field(default_factory=list, max_length=10)
    demo_mode: bool = False
    save_to_workspace: bool = True
    brand_state: str = Field(default="", max_length=64)
    brand_gstin: str = Field(default="", max_length=20)


class GmailSyncedItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    gmail_message_id: str
    gmail_attachment_id: str
    account_label: str = ""
    sender: str
    subject: str
    received_at: str = ""
    filename: str
    bill_id: str = ""
    status: str  # "imported" | "skipped_duplicate" | "skipped_unsupported" | "skipped_filtered" | "extraction_error"
    safe_end_state: SafeEndState
    vendor_name: str = ""
    invoice_no: str = ""
    total_amount: Decimal = Field(default=Decimal("0.00"))
    plain_english_note: str = ""


class GmailSyncResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    mode: str
    query_used: str
    accounts_synced: int = 0
    emails_scanned: int
    imported_count: int
    duplicate_skipped_count: int
    cross_inbox_duplicate_count: int = 0
    unsupported_skipped_count: int
    filtered_out_count: int = 0
    needs_review_count: int
    auto_verified_count: int
    hard_blocked_count: int
    saved_to_workspace: bool
    items: tuple[GmailSyncedItem, ...] = ()
    drafts: tuple[PurchaseBillDraft, ...] = ()
    batch: PurchaseBillBatchResult | None = None
    plain_english_summary: str


# --- Guided Browser Co-Pilot ("Browser Use") Schemas ---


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
    brand_name: str = Field(default="Lemon Apparel Studio Pvt. Ltd.", min_length=1, max_length=200)
    legal_name_pan: str = Field(default="LEMON APPAREL STUDIO PRIVATE LIMITED", max_length=200)
    pan: str = Field(default="AABCL1234C", max_length=16)
    brand_gstin: str = Field(default="27AABCL1234C1Z4", max_length=20)
    entity_type: EntityType = EntityType.PRIVATE_LIMITED
    state_code: str = Field(default="MH", max_length=64)
    district: str = Field(default="Mumbai", max_length=80)
    category: str = Field(default="apparel", max_length=40)
    activity_model: BusinessActivityModel = BusinessActivityModel.CONTRACT_JOB_WORK_OWN_DESIGN
    premises_type: PremisesType = PremisesType.RENTED
    owner_name_matches_electricity_bill: bool = True
    has_noc_from_owner: bool = True
    email: str = Field(default="founder@lemonapparel.in", max_length=120)
    mobile: str = Field(default="9820012345", max_length=20)
    return_period: str = Field(default_factory=default_return_period, max_length=12)
    udyam_registered: bool = True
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


# --- Founder-First Plain-English OS Schemas ---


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
