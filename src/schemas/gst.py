"""Core Pydantic v2 schemas: GST 2.0, reconciliation, HSN, invoicing, and credit note schemas.

All monetary values, tax rates, and quantities use exact Decimal precision.
Floats are strictly forbidden in this module.
"""

from datetime import date
from decimal import Decimal
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field

from src.schemas.common import MAX_SAFE_MONEY, MAX_SAFE_QTY, PaymentMode, SafeEndState, ShipmentStatus, TaxSupplyType, TriageBucket

__all__ = [
    "LineItem",
    "GSTCheckRequest",
    "GSTCheckResult",
    "ReconciliationException",
    "Posting",
    "Voucher",
    "ShopifyTaxLine",
    "ShopifyOrderLine",
    "ShopifyOrder",
    "SalesOrderFix",
    "SalesOrderFixRequest",
    "SalesProduct",
    "SalesProductUpsertItem",
    "SalesProductsUpdateRequest",
    "ShiprocketShipment",
    "RazorpaySettlement",
    "CreditNoteTaxLine",
    "CreditNote",
    "SalesReconRequest",
    "RCMCheckRequest",
    "HSNRateSchedule",
    "HSNRateCheck",
    "HSNEntry",
    "GSTINValidationResult",
    "MultiSlabItemInput",
    "MultiSlabItemResult",
    "Table12HSNRow",
    "MultiSlabCheckRequest",
    "MultiSlabCheckResult",
    "SKUHsnOverrideRecord",
    "SKUHsnOverrideUpsertRequest",
    "InvertedDutyCheckRequest",
    "InvertedDutyCheckResult",
    "Rule46InvoiceRequest",
    "Rule46InvoiceResult",
    "GSPOutwardSupplyLine",
    "SalesReconSummary",
]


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


class ShopifyTaxLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = ""
    rate_pct: Decimal | None = None
    amount: Decimal = Field(default=Decimal("0.00"))


class ShopifyOrderLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    sku: str = ""
    title: str
    quantity: Decimal = Field(default=Decimal("1"))
    unit_price: Decimal = Field(default=Decimal("0.00"))
    line_discount: Decimal = Field(default=Decimal("0.00"))
    hsn_code: str = ""
    tax_rate_pct: Decimal | None = Field(default=None, ge=Decimal("0"), le=Decimal("100"))
    # Shopify's "Lineitem taxable": was the product taxable when it was ordered?
    taxable: bool | None = None
    # GST taken out of a price that was shown without GST (founder's answer "GST is due").
    gst_from_price: Decimal = Field(default=Decimal("0.00"))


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
    shopify_id: str = ""
    shipping_country: str = ""
    payment_references: tuple[str, ...] = ()
    tax_lines: tuple[ShopifyTaxLine, ...] = ()
    subtotal: Decimal = Field(default=Decimal("0.00"))
    shipping: Decimal = Field(default=Decimal("0.00"))
    shipping_rate_pct: Decimal | None = None
    discount_amount: Decimal = Field(default=Decimal("0.00"))
    taxes: Decimal = Field(default=Decimal("0.00"))
    total: Decimal = Field(default=Decimal("0.00"))
    refunded_amount: Decimal = Field(default=Decimal("0.00"))
    currency: str = "INR"
    zero_gst_confirmed: bool = False
    gst_in_price: bool = False
    charged_gst_confirmed: bool = False
    export_choice: Literal["", "with_tax", "without_tax"] = ""
    refund_item: str = ""
    external_invoice_no: str = ""
    external_invoice_date: date | None = None
    external_credit_note_no: str = ""
    external_credit_note_date: date | None = None
    external_invoice_source: str = ""
    lines: tuple[ShopifyOrderLine, ...] = ()
    notes: str = ""


class SalesOrderFix(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    buyer_state: str = ""
    buyer_gstin: str | None = None
    no_buyer_gstin: bool = False
    export_choice: str = ""
    zero_gst_confirmed: bool | None = None
    gst_in_price: bool | None = None
    charged_gst_confirmed: bool | None = None
    refund_item: str = ""
    clear: bool = False


class SalesOrderFixRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    fixes: list[SalesOrderFix] = Field(..., min_length=1, max_length=500)
    company_id: str | None = None


class SalesProduct(BaseModel):
    model_config = ConfigDict(frozen=True)

    product_key: str
    sku: str
    title: str
    orders_count: int
    sales_value: Decimal
    hsn_code: str
    hsn_source: str
    gst_rate_pct: Decimal | None = None
    needs_code: bool
    min_digits: int


class SalesProductUpsertItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    product_key: str
    sku: str = ""
    title: str = ""
    hsn_code: str
    gst_rate_pct: Decimal | None = None


class SalesProductsUpdateRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    items: list[SalesProductUpsertItem] = Field(..., min_length=1, max_length=500)
    company_id: str | None = None


class ShiprocketShipment(BaseModel):
    model_config = ConfigDict(frozen=True)

    order_id: str
    awb: str
    courier_name: str = ""
    status: ShipmentStatus
    # The customer sends the order back. This is a second parcel, not the delivery itself.
    is_customer_return: bool = False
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
    payment_id: str = ""
    match_references: tuple[str, ...] = ()


class CreditNoteTaxLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    gst_rate_pct: Decimal
    hsn_code: str = ""
    uqc: str = "PCS"
    quantity: Decimal = Field(default=Decimal("1"))
    taxable_value: Decimal
    cgst: Decimal = Field(default=Decimal("0.00"))
    sgst: Decimal = Field(default=Decimal("0.00"))
    igst: Decimal = Field(default=Decimal("0.00"))


class CreditNote(BaseModel):
    model_config = ConfigDict(frozen=True)

    credit_note_no: str
    invoice_number: str = ""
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
    tax_lines: tuple[CreditNoteTaxLine, ...] = ()
    date_is_estimated: bool = False
    export_kind: str = ""


class SalesReconRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    seller_state: str
    shopify_csv: str
    shiprocket_csv: str = ""
    razorpay_csv: str = ""
    recon_date: date | None = None
    company_id: str | None = None
    return_period: str | None = None
    replace_old_months: bool = False


class RCMCheckRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    usd_amount: Decimal
    fx_rate: Decimal = Field(default=Decimal("85.00"))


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


class HSNRateCheck(BaseModel):
    model_config = ConfigDict(frozen=True)

    words: tuple[str, ...] = ()
    unless_words: tuple[str, ...] = ()
    rate: Decimal
    question: str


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
    keywords: tuple[str, ...] = ()
    rate_checks: tuple[HSNRateCheck, ...] = ()
    source_note: str = ""


class GSTINValidationResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    gstin: str
    valid: bool
    state_code: str = ""
    state_name: str = ""
    pan: str = ""
    error: str = ""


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
    invoice_number: str = ""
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
    order_id: str = ""  # the marketplace's order number, to find one sale or return in two files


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
