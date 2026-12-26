"""Core Pydantic v2 schemas: multi-channel reconciliation, ISD, e-invoice, and marketplace schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from datetime import date
from decimal import Decimal
from enum import Enum
import re
from typing import Any
from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.schemas.common import MAX_SAFE_MONEY, SafeEndState, TaxSupplyType, default_return_period, default_today_ist
from src.schemas.gst import GSPOutwardSupplyLine, Posting, ReconciliationException

__all__ = [
    "SalesChannel",
    "ChannelOperatingModel",
    "ISDDistributionMethod",
    "EInvoiceDocType",
    "EInvoiceSupplyCategory",
    "MultiChannelOrderLine",
    "MultiChannelReconRequest",
    "ChannelLineAuditResult",
    "MultiChannelReconResult",
    "ISDRecipientBranch",
    "ISDServiceBill",
    "ISDGstr6Request",
    "ISDBranchAllocation",
    "ISDGstr6Result",
    "EInvoiceLineItem",
    "EInvoicePreFlightRequest",
    "EInvoicePreFlightResult",
    "AmazonMTRRow",
    "AmazonMTRParseResult",
    "AmazonSettlementRow",
    "AmazonSettlementParseResult",
    "FlipkartSalesRow",
    "FlipkartSalesParseResult",
    "FlipkartSettlementRow",
    "FlipkartSettlementParseResult",
    "ChannelSalesRow",
    "ChannelSalesParseResult",
    "ChannelSettlementRow",
    "ChannelSettlementParseResult",
    "MarketplaceCSVImportRequest",
    "MarketplaceCSVImportResponse",
    "MarketplaceSalesRunRecord",
    "MarketplacePayout",
]


class SalesChannel(str, Enum):
    AMAZON_IN = "amazon_in"
    FLIPKART = "flipkart"
    BLINKIT_B2B_PO = "blinkit_b2b_po"
    ZEPTO_B2B_PO = "zepto_b2b_po"
    MYNTRA = "myntra"
    MEESHO = "meesho"
    NYKAA = "nykaa"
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
    credit_note_date: date | None = None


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
    credit_note_date: date | None = None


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


class ChannelSalesRow(BaseModel):
    """Normalized sales/return/PO row parsed from Blinkit, Zepto, Meesho, or Nykaa files."""

    model_config = ConfigDict(frozen=True)

    row_number: int
    channel: SalesChannel
    operating_model: ChannelOperatingModel
    seller_gstin: str = ""
    buyer_gstin: str = ""
    order_id: str = ""
    po_number: str = ""
    invoice_number: str = ""
    invoice_date: date
    is_return: bool = False
    credit_note_no: str = ""
    credit_note_date: date | None = None
    sku: str = ""
    hsn_code: str = ""
    quantity: Decimal = Field(default=Decimal("1"))
    ship_from_state: str = ""
    ship_to_state: str = ""
    taxable_value: Decimal = Field(default=Decimal("0.00"))
    cgst: Decimal = Field(default=Decimal("0.00"))
    sgst: Decimal = Field(default=Decimal("0.00"))
    igst: Decimal = Field(default=Decimal("0.00"))
    cess: Decimal = Field(default=Decimal("0.00"))
    total_tax: Decimal = Field(default=Decimal("0.00"))
    invoice_amount: Decimal = Field(default=Decimal("0.00"))
    tcs_amount: Decimal = Field(default=Decimal("0.00"))
    tds_194o_amount: Decimal = Field(default=Decimal("0.00"))
    short_receipt_deduction: Decimal = Field(default=Decimal("0.00"))


class ChannelSalesParseResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    channel: SalesChannel
    operating_model: ChannelOperatingModel
    rows: tuple[ChannelSalesRow, ...] = ()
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
    tcs_total: Decimal = Field(default=Decimal("0.00"))
    tds_194o_total: Decimal = Field(default=Decimal("0.00"))
    short_receipt_total: Decimal = Field(default=Decimal("0.00"))
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()


class ChannelSettlementRow(BaseModel):
    """Normalized settlement/payout row parsed from Blinkit, Zepto, Meesho, or Nykaa files."""

    model_config = ConfigDict(frozen=True)

    row_number: int
    channel: SalesChannel
    utr_or_ref: str = ""
    payment_date: date | None = None
    order_or_po_id: str = ""
    invoice_number: str = ""
    gross_amount: Decimal = Field(default=Decimal("0.00"))
    commission_fee: Decimal = Field(default=Decimal("0.00"))
    commission_gst: Decimal = Field(default=Decimal("0.00"))
    tcs_deducted: Decimal = Field(default=Decimal("0.00"))
    tds_deducted: Decimal = Field(default=Decimal("0.00"))
    short_receipt_deduction: Decimal = Field(default=Decimal("0.00"))
    net_payout_amount: Decimal = Field(default=Decimal("0.00"))


class ChannelSettlementParseResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    channel: SalesChannel
    rows: tuple[ChannelSettlementRow, ...] = ()
    total_gross_amount: Decimal = Field(default=Decimal("0.00"))
    total_commission_fee: Decimal = Field(default=Decimal("0.00"))
    total_commission_gst: Decimal = Field(default=Decimal("0.00"))
    total_tcs: Decimal = Field(default=Decimal("0.00"))
    total_tds: Decimal = Field(default=Decimal("0.00"))
    total_short_receipt: Decimal = Field(default=Decimal("0.00"))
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
    return_period: str | None = None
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
    save_to_workspace: bool = True

    @field_validator("return_period")
    @classmethod
    def _validate_return_period(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not re.fullmatch(r"(0[1-9]|1[0-2])[0-9]{4}", cleaned):
            raise ValueError(
                f"Return period '{value}' must be 6 digits MMYYYY (e.g. '122026' for Dec 2026)."
            )
        if int(cleaned[2:]) < 2017 or int(cleaned[2:]) > 2100:
            raise ValueError(
                f"Return period year '{int(cleaned[2:])}' is out of supported GST range (2017-2100)."
            )
        return cleaned


class MarketplacePayout(BaseModel):
    """One amount a marketplace sent to the bank, taken from its settlement file."""

    model_config = ConfigDict(frozen=True)

    channel: str
    reference: str = Field(..., min_length=1)
    paid_on: date
    amount: Decimal = Field(..., ge=-MAX_SAFE_MONEY, le=MAX_SAFE_MONEY)


class MarketplaceSalesRunRecord(BaseModel):
    """Saved marketplace CSV import / reconciliation run persisted in SQLite."""

    model_config = ConfigDict(frozen=True)

    run_id: str
    company_id: str = "default"
    return_period: str
    channel: str
    summary: dict[str, Any] = Field(default_factory=dict)
    outward_lines: tuple[GSPOutwardSupplyLine, ...] = ()
    outward_lines_count: int = 0
    created_at: str = ""


class MarketplaceCSVImportResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    safe_end_state: SafeEndState
    channel: SalesChannel
    rows_parsed: int = 0
    lines_generated: tuple[MultiChannelOrderLine, ...] = ()
    parse_summary: dict[str, Any] = Field(default_factory=dict)
    reconciliation: MultiChannelReconResult | None = None
    affected_periods: list[str] = Field(default_factory=list)
    invoices_total: int = 0
    invoices_included: int = 0
    gst_problems: list[ReconciliationException] = Field(default_factory=list)
    payout_notes: list[str] = Field(default_factory=list)
    warnings: tuple[str, ...] = ()
    exceptions: tuple[ReconciliationException, ...] = ()
    plain_english_summary: str = ""
