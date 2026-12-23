"""Core Pydantic v2 schemas: GST filing preparation, IMS, GSTR-3B preparation schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from datetime import date
from decimal import Decimal
from enum import Enum
from typing import Any
from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import EntityType, MAX_SAFE_MONEY, SafeEndState, default_return_period, default_today_ist
from src.schemas.gst import GSPOutwardSupplyLine, ReconciliationException

__all__ = [
    "GSPAuthMode",
    "IMSAction",
    "IMSDocumentType",
    "IMSInvoiceRecord",
    "IMSProcessedItem",
    "IMSRecomputeRequest",
    "IMSRecomputeResult",
    "Rule26AuthRoutingResult",
    "GSTR3BCashUtilization",
    "GSPFilingPrepareRequest",
    "GSPFilingPrepareResult",
    "OpeningCreditLedgerRecord",
    "OpeningCreditLedgerUpdateRequest",
    "BillCreditChoiceRequest",
    "UnifiedFilingPrepareRequest",
]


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
    table_4b1_igst_reversal: Decimal = Field(default=Decimal("0.00"))
    table_4b1_cgst_reversal: Decimal = Field(default=Decimal("0.00"))
    table_4b1_sgst_reversal: Decimal = Field(default=Decimal("0.00"))
    table_4b1_sec_17_5_reversal: Decimal = Field(default=Decimal("0.00"))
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
    table_4a2_import_services_itc: Decimal = Field(default=Decimal("0.00"))
    table_4a5_eligible_itc: Decimal = Field(default=Decimal("0.00"))
    table_4b2_itc_reversal: Decimal = Field(default=Decimal("0.00"))
    table_4b1_sec_17_5_reversal: Decimal = Field(default=Decimal("0.00"))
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
    rcm_import_services_igst: Decimal = Field(
        default=Decimal("0.00"), ge=Decimal("0.00"), le=MAX_SAFE_MONEY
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
    table_4b1_sec_17_5_reversal: Decimal = Field(default=Decimal("0.00"))
    gstr3b_table3_1_hard_locked: bool = True
    rule_88d_compliant: bool = True
    gsp_compliance_note: str = ""
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""
    negative_liability_igst: Decimal = Field(default=Decimal("0.00"))
    negative_liability_cgst: Decimal = Field(default=Decimal("0.00"))
    negative_liability_sgst: Decimal = Field(default=Decimal("0.00"))
    inter_sup_negative_txval: Decimal = Field(default=Decimal("0.00"))
    inter_sup_negative_iamt: Decimal = Field(default=Decimal("0.00"))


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


class BillCreditChoiceRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    bill_id: str = ""
    return_period: str = ""
    choice: str = ""
    company_id: str | None = None


class UnifiedFilingPrepareRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    company_id: str | None = None
    as_of_date: date | None = None
    auth_mode: GSPAuthMode | None = None
    opening_itc_igst: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    opening_itc_cgst: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    opening_itc_sgst: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    persist_opening_itc: bool = False
    late_adjustments: list[GSPOutwardSupplyLine] = Field(default_factory=list, max_length=500)
    gstr1_already_filed: bool = False
    gstr1a_already_filed: bool = False
    gstr3b_already_filed: bool = False
    claimed_itc_override: Decimal | None = Field(default=None, ge=Decimal("0.00"), le=MAX_SAFE_MONEY)
    carry_forward_bill_ids: list[str] = Field(default_factory=list, max_length=500)
    nil_return_confirmed: bool = False
